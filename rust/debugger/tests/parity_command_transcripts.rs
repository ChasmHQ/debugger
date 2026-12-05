//! Differential gate for the command layer over live sessions.
//!
//! Replays `tests/parity/reference/commands_live.json`
//! (`tests/parity/gen_command_transcripts.py`): every scenario rebuilds the same Bank /
//! Callee chain, drives the same traced transaction, and runs each recorded command
//! through `CommandProcessor::execute`, comparing the full `CommandResult` and the
//! snapshot after it. The evaluator, cheatcode engine, assembly and restart target are
//! supplied through the processor's traits from the recorded stub answers, exactly as the
//! generator stubbed them on the Python side.

use std::sync::Mutex;
use std::collections::{HashMap, VecDeque};
use std::sync::Arc;

use chasm_debugger::commands::processor::{
    AsmRow, AssemblyRunner, CheatArgument, CheatExecutor, Clipboard, CommandEventRecord,
    CommandProcessor, EvalOutcome, EvalValue, ExpressionEvaluator, RestartFactory,
};
use chasm_debugger::commands::result::CommandResult;
use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent, SnapshotView};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, TransactionRequest};
use revm::primitives::{Address, Bytes, U256};
use serde_json::{Value, json};

mod common;
use common::*;

type Queue = Arc<Mutex<VecDeque<Value>>>;

fn parity_dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference")
}

fn reference() -> Value {
    serde_json::from_slice(&std::fs::read(parity_dir().join("commands_live.json")).expect("read commands_live.json"))
        .expect("parse commands_live.json")
}

fn queue(items: &Value) -> Queue {
    Arc::new(Mutex::new(items.as_array().cloned().unwrap_or_default().into()))
}

fn pop(queue: &Queue, what: &str) -> Value {
    queue.lock().unwrap().pop_front().unwrap_or_else(|| panic!("unexpected {what}: the recorded queue is empty"))
}

fn text(value: &Value, key: &str) -> String {
    value[key].as_str().unwrap_or_default().to_string()
}

// ======================================================================
// recorded answers
// ======================================================================

fn eval_value(value: &Value) -> EvalValue {
    if value.get("none").is_some() {
        return EvalValue::None;
    }
    if let Some(flag) = value.get("bool").and_then(Value::as_bool) {
        return EvalValue::Bool(flag);
    }
    if let Some(bytes) = value.get("bytes").and_then(Value::as_str) {
        return EvalValue::Bytes(hex_decode(bytes));
    }
    if let Some(number) = value.get("int").and_then(Value::as_str) {
        return match number.parse::<i128>() {
            Ok(signed) if signed < 0 => EvalValue::Int(signed),
            Ok(signed) => EvalValue::Word(U256::from(signed as u128)),
            Err(_) => EvalValue::Word(U256::from_str_radix(number, 10).unwrap_or(U256::ZERO)),
        };
    }
    if let Some(text) = value.get("text").and_then(Value::as_str) {
        return EvalValue::Text(text.to_string());
    }
    if let Some(items) = value.get("list").and_then(Value::as_array) {
        return EvalValue::List(items.iter().map(eval_value).collect());
    }
    panic!("unknown recorded value {value}");
}

fn eval_outcome(result: &Value) -> EvalOutcome {
    EvalOutcome {
        expression: text(result, "expression"),
        type_name: text(result, "type_name"),
        abi_type: text(result, "abi_type"),
        value: eval_value(&result["value"]),
        display: text(result, "display"),
        raw: hex_decode(result["raw"].as_str().unwrap_or("")),
        gas_used: result["gas_used"].as_u64().unwrap_or(0),
        compile_ms: 0.0,
        kept: result["kept"].as_bool().unwrap_or(false),
        void: result["void"].as_bool().unwrap_or(false),
    }
}

struct ReplayEvaluator {
    calls: Queue,
}

impl ExpressionEvaluator for ReplayEvaluator {
    fn evaluate(&mut self, _session: &mut LiveSession, expression: &str, keep: bool, _frame: Option<usize>, _internal: Option<usize>) -> Result<EvalOutcome, String> {
        let call = pop(&self.calls, "evaluate call");
        assert_eq!(text(&call, "expression"), expression, "evaluate expression");
        assert_eq!(call["keep"].as_bool().unwrap_or(false), keep, "evaluate keep for {expression}");
        if let Some(error) = call["error"].as_str() {
            return Err(error.to_string());
        }
        Ok(eval_outcome(&call["result"]))
    }
}

struct ReplayCheats {
    literals: Queue,
    encode: Queue,
    apply: Queue,
    format: Queue,
}

impl CheatExecutor for ReplayCheats {
    fn is_literal(&self, text_in: &str) -> bool {
        let call = pop(&self.literals, "is_cheat_literal call");
        assert_eq!(text(&call, "text"), text_in, "is_cheat_literal text");
        call["result"].as_bool().unwrap_or(false)
    }

    fn encode_call(&mut self, name: &str, args: &[CheatArgument]) -> Result<Vec<u8>, String> {
        let call = pop(&self.encode, "cheat encode call");
        assert_eq!(text(&call, "name"), name, "cheat encode name");
        let recorded: Vec<String> = call["args"].as_array().unwrap().iter().map(|arg| arg.as_str().unwrap().to_string()).collect();
        let shown: Vec<String> = args.iter().map(|arg| arg.text.clone()).collect();
        assert_eq!(recorded, shown, "cheat encode args for {name}");
        if let Some(error) = call["error"].as_str() {
            return Err(error.to_string());
        }
        Ok(hex_decode(call["calldata"].as_str().unwrap()))
    }

    fn format_result(&mut self, name: &str, output: &[u8]) -> String {
        let call = pop(&self.format, "cheat format call");
        assert_eq!(text(&call, "name"), name, "cheat format name");
        assert_eq!(text(&call, "output"), hex_lower(output), "cheat format output");
        text(&call, "result")
    }

    fn apply(&mut self, _session: &mut LiveSession, calldata: &[u8]) -> Result<Vec<u8>, String> {
        let call = pop(&self.apply, "cheat apply call");
        assert_eq!(text(&call, "calldata"), hex_lower(calldata), "cheat apply calldata");
        if let Some(error) = call["error"].as_str() {
            return Err(error.to_string());
        }
        Ok(hex_decode(call["output"].as_str().unwrap_or("")))
    }
}

struct ReplayAssembly {
    builtin_heads: HashMap<String, bool>,
    lexes: HashMap<String, bool>,
    runs: Queue,
}

impl AssemblyRunner for ReplayAssembly {
    fn has_builtin_head(&self, line: &str) -> bool {
        *self.builtin_heads.get(line).unwrap_or_else(|| panic!("no recorded has_builtin_head for {line:?}"))
    }

    fn lexes(&self, source: &str) -> bool {
        *self.lexes.get(source).unwrap_or_else(|| panic!("no recorded lexes for {source:?}"))
    }

    fn run(&mut self, _session: &mut LiveSession, source: &str) -> Result<Vec<AsmRow>, String> {
        let call = pop(&self.runs, "assembly run call");
        assert_eq!(text(&call, "source"), source, "assembly source");
        if let Some(error) = call["error"].as_str() {
            return Err(error.to_string());
        }
        Ok(call["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| AsmRow {
                text: text(row, "text"),
                value: row["value"].as_u64().map(U256::from),
                gas: row["gas"].as_u64().unwrap_or(0),
            })
            .collect())
    }
}

struct ReplayClipboard {
    texts: Queue,
}

impl Clipboard for ReplayClipboard {
    fn copy(&mut self, text_in: &str) -> Result<String, String> {
        let call = pop(&self.texts, "clipboard call");
        assert_eq!(text(&call, "text"), text_in, "clipboard text");
        Ok("stub-clipboard".to_string())
    }
}

struct ReplayRestart {
    calls: Queue,
    console_address: Address,
    stop_at_start: bool,
    /// Python keeps `_restart_argv` across calls; `run` with no arguments replays it.
    retained: Vec<String>,
}

impl RestartFactory for ReplayRestart {
    fn restart(&mut self, session: &mut LiveSession, argv: Option<Vec<String>>) -> Result<SessionEvent, String> {
        let effective = match argv {
            Some(argv) => {
                self.retained = argv.clone();
                argv
            }
            None => self.retained.clone(),
        };
        let call = pop(&self.calls, "restart call");
        let recorded: Vec<String> = call["argv"].as_array().unwrap().iter().map(|arg| arg.as_str().unwrap().to_string()).collect();
        assert_eq!(recorded, effective, "restart argv");
        let data = hex_decode(call["data"].as_str().unwrap());
        // Python's restart drains the current run with detach before resetting.
        if session.finished.is_none() {
            loop {
                match session.run(StepMode::Run, 1, None)? {
                    SessionEvent::Finished(_) => break,
                    SessionEvent::Paused(_) => {}
                }
            }
        }
        session.restart_state(self.stop_at_start);
        let mut transaction = TransactionRequest::call(DEFAULT_CALLER, self.console_address, data);
        transaction.gas_limit = 30_000_000;
        session.transact(transaction)?;
        session.run(StepMode::Run, 1, None)
    }
}

// ======================================================================
// snapshot and result shapes
// ======================================================================

fn snapshot_json(view: Option<&SnapshotView>) -> Value {
    match view {
        None => Value::Null,
        Some(view) => json!({
            "pc": view.pc.to_string(),
            "step": view.step.to_string(),
            "line": view.line.to_string(),
            "depth": view.depth.to_string(),
            "gas_remaining": view.gas_remaining.to_string(),
            "gas_used": view.gas_used.to_string(),
            "gas_refund": view.gas_refund.to_string(),
            "stack_len": view.stack.len().to_string(),
            "memory_size": view.memory_size.to_string(),
            "backtrace_len": view.backtrace.len().to_string(),
            "stop_reason": view.stop_reason,
            "mnemonic": view.mnemonic,
            "contract_name": view.contract_name,
            "source_key": view.source_key,
            "annotation": view.annotation,
            "hit_breakpoints": view.hit_breakpoints,
            "function": view.function.as_ref().map(|function| function.signature()),
        }),
    }
}

fn event_json(result: &CommandResult) -> Value {
    let Some(event) = result.event.as_ref() else {
        return Value::Null;
    };
    match event.downcast_ref::<CommandEventRecord>() {
        Some(CommandEventRecord::Paused(view)) => json!({"kind": "paused", "snapshot": snapshot_json(Some(view))}),
        Some(CommandEventRecord::Finished { ok, error }) => json!({"kind": "finished", "ok": ok, "error": error}),
        None => panic!("CommandResult carried an unknown event"),
    }
}

// ======================================================================
// the replay
// ======================================================================

fn new_session() -> LiveSession {
    let project = load_build_info(&parity_dir().join("bank-build-info.json")).expect("load build-info");
    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project, accounts, false);
    session.armed = true;
    session
}

fn transaction(request: &Value) -> TransactionRequest {
    let data = hex_decode(request["data"].as_str().unwrap());
    let mut transaction = match request["to"].as_str() {
        Some(to) => TransactionRequest::call(DEFAULT_CALLER, address(to), data),
        None => TransactionRequest::create(DEFAULT_CALLER, data),
    };
    transaction.gas_limit = 30_000_000;
    transaction.value = decimal(&request["value"]);
    transaction
}

fn drive_setup(session: &mut LiveSession, request: &Value) {
    session.transact(transaction(request)).expect("setup transact");
    loop {
        match session.run(StepMode::Run, 1, None).expect("setup run") {
            SessionEvent::Finished(_) => break,
            SessionEvent::Paused(view) => panic!("setup paused at pc 0x{:x}", view.pc),
        }
    }
}

fn run_scenario(scenario: &Value, stop_at_start: bool, console_address: Address) {
    let name = scenario["name"].as_str().unwrap();
    eprintln!("scenario: {name}");
    let mut session = new_session();
    for request in scenario["setup"].as_array().unwrap() {
        drive_setup(&mut session, request);
    }
    for breakpoint in scenario["breakpoints"].as_array().map(Vec::as_slice).unwrap_or(&[]) {
        if breakpoint["op"].as_str() == Some("function") {
            session.break_at_function(breakpoint["name"].as_str().unwrap(), false, None).expect("break_at_function");
        } else {
            let line = breakpoint["line"].as_u64().unwrap() as usize;
            session.break_at_line(breakpoint["source"].as_str().unwrap(), line, false, None).expect("break_at_line");
        }
    }

    let stubs = &scenario["final"]["stubs"];
    let condition_calls = queue(&stubs["conditions"]);
    let conditions = condition_calls.clone();
    session.set_condition_hook(Box::new(move |_engine, _frame, _locals, expression| {
        let call = pop(&conditions, "condition call");
        if text(&call, "expression") != expression {
            return Err(format!("condition {} != {expression}", text(&call, "expression")));
        }
        if let Some(error) = call["error"].as_str() {
            return Err(error.to_string());
        }
        Ok(call["result"].as_bool().unwrap_or(false))
    }));

    if scenario["opening"].as_bool().unwrap_or(false) {
        session.arm_opening_stop();
    }
    session.transact(transaction(&scenario["trace"])).expect("trace transact");
    let first = session.run(StepMode::Run, 1, None).expect("trace run");
    assert!(matches!(first, SessionEvent::Paused(_)), "{name}: first event was not a pause");

    let eval_calls = queue(&stubs["eval"]);
    let cheat_literals = queue(&stubs["cheat_literals"]);
    let cheat_encode = queue(&stubs["cheat_encode"]);
    let cheat_apply = queue(&stubs["cheat_apply"]);
    let cheat_format = queue(&stubs["cheat_format"]);
    let asm_runs = queue(&stubs["asm_runs"]);
    let clipboard = queue(&stubs["clipboard"]);
    let restarts = queue(&stubs["restarts"]);

    let builtin_heads: HashMap<String, bool> = stubs["builtin_heads"].as_object().unwrap().iter().map(|(key, value)| (key.clone(), value.as_bool().unwrap())).collect();
    let lexes: HashMap<String, bool> = stubs["lexes"].as_object().unwrap().iter().map(|(key, value)| (key.clone(), value.as_bool().unwrap())).collect();

    let mut processor = CommandProcessor::new(session);
    processor.evaluator = Some(Box::new(ReplayEvaluator { calls: eval_calls.clone() }));
    processor.cheats = Some(Box::new(ReplayCheats { literals: cheat_literals.clone(), encode: cheat_encode.clone(), apply: cheat_apply.clone(), format: cheat_format.clone() }));
    processor.assembly = Some(Box::new(ReplayAssembly { builtin_heads, lexes, runs: asm_runs.clone() }));
    processor.clipboard = Some(Box::new(ReplayClipboard { texts: clipboard.clone() }));
    processor.restart = Some(Box::new(ReplayRestart { calls: restarts.clone(), console_address, stop_at_start, retained: Vec::new() }));

    for (index, record) in scenario["commands"].as_array().unwrap().iter().enumerate() {
        let line = record["command"].as_str().unwrap();
        eprintln!("  [{index}] {line}");
        let result = processor.execute(line);
        let actual = json!({
            "lines": result.lines,
            "notice": result.notice,
            "error": result.error,
            "resumed": result.resumed,
            "quit": result.quit,
            "mutated": result.mutated,
            "event": event_json(&result),
        });
        if actual != record["result"] {
            // Drain before failing: a panic while the engine is paused delays the drop.
            processor.session.detach();
            panic!("{name}: command {line:?}
  ours: {actual}
  reference: {}", record["result"]);
        }
        let snapshot = snapshot_json(processor.session.last_snapshot.as_ref());
        if snapshot != record["snapshot"] {
            processor.session.detach();
            panic!("{name}: snapshot after {line:?}
  ours: {snapshot}
  reference: {}", record["snapshot"]);
        }
    }

    let final_record = &scenario["final"];
    assert_eq!(json!(processor.session.breakpoints.listing()), final_record["listing"], "{name}: listing");
    assert_eq!(json!(processor.session.console_lines), final_record["console_lines"], "{name}: console lines");
    assert_eq!(json!(processor.session.last_revert), final_record["last_revert"], "{name}: last revert");
    let run_finished = processor.session.finished.is_some() && !processor.session.is_paused();
    assert_eq!(json!(run_finished), final_record["finished"], "{name}: finished");
    assert_eq!(snapshot_json(processor.session.last_snapshot.as_ref()), final_record["last_snapshot"], "{name}: final snapshot");

    for (label, queue) in [
        ("evaluate", &eval_calls),
        ("condition", &condition_calls),
        ("is_cheat_literal", &cheat_literals),
        ("cheat encode", &cheat_encode),
        ("cheat apply", &cheat_apply),
        ("cheat format", &cheat_format),
        ("assembly run", &asm_runs),
        ("clipboard", &clipboard),
        ("restart", &restarts),
    ] {
        assert!(queue.lock().unwrap().is_empty(), "{name}: {label} queue has {} unused entr(ies)", queue.lock().unwrap().len());
    }

    processor.session.detach();
}

#[test]
fn command_transcripts_match_the_python_sessions() {
    let reference = reference();
    let stop_at_start = reference["stop_at_start"].as_bool().unwrap_or(false);
    let console_address = address(reference["console_address"].as_str().unwrap());
    let scenarios = reference["scenarios"].as_array().unwrap();
    assert_eq!(scenarios.len(), 6, "scenario corpus shrank");
    let commands: usize = scenarios.iter().map(|scenario| scenario["commands"].as_array().unwrap().len()).sum();
    assert!(commands >= 300, "command corpus shrank: {commands}");
    for scenario in scenarios {
        eprintln!("running {}", scenario["name"]);
        run_scenario(scenario, stop_at_start, console_address);
        eprintln!("done {}", scenario["name"]);
    }
}
