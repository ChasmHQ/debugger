//! Differential gate for inline assembly (Yul): the builtin table, the blocked list, the
//! lexer/parser decision and `YulRunner` transcripts on a paused Bank session, against
//! the reference recorded from the Python oracle by
//! `tests/parity/gen_assembly_reference.py`.
//!
//! Each program in the reference starts from a freshly recorded pause (the `deposit()`
//! call broken at `emit Deposited(...)`), so the replay rebuilds that session per program
//! and compares both the rows and the frame's state after the run.

use std::path::PathBuf;

use chasm_debugger::artifact::Project;
use chasm_debugger::assembly::{self, YulRunner};
use chasm_debugger::commands::processor::{AsmRow, AssemblyRunner};
use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent, SnapshotView};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, CommandValue, Finished, StateCommand, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, TransactionRequest};
use revm::primitives::{Bytes, U256};
use serde_json::{Value, json};

mod common;
use common::*;

fn parity_dir() -> PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference")
}

fn reference() -> Value {
    serde_json::from_slice(&std::fs::read(parity_dir().join("assembly.json")).expect("read assembly.json")).expect("parse assembly.json")
}

fn project() -> Project {
    load_build_info(&parity_dir().join("bank-build-info.json")).expect("load build-info")
}

fn new_session(project: &Project) -> LiveSession {
    // The accounts Python's `RevmChain()` starts with.
    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project.clone(), accounts, false);
    session.armed = true;
    session
}

fn request(value: &Value) -> TransactionRequest {
    let data = hex_decode(value["data"].as_str().unwrap());
    let mut transaction = match value["to"].as_str() {
        Some(to) => TransactionRequest::call(DEFAULT_CALLER, address(to), data),
        None => TransactionRequest::create(DEFAULT_CALLER, data),
    };
    transaction.gas_limit = value["gas_limit"].as_u64().unwrap();
    transaction.value = decimal(&value["value"]);
    transaction
}

fn run_to_end(session: &mut LiveSession) -> Finished {
    loop {
        match session.run(StepMode::Run, 1, None).expect("run") {
            SessionEvent::Finished(finished) => return finished,
            SessionEvent::Paused(_) => continue,
        }
    }
}

/// Python's `paused_session`: fresh Bank deployment, then `deposit()` broken at line 53.
fn paused_session(project: &Project, reference: &Value) -> (LiveSession, SnapshotView) {
    let mut session = new_session(project);
    let setup = &reference["setup"];
    for create in setup["transactions"].as_array().unwrap() {
        session.transact(request(create)).expect("setup transact");
        let finished = run_to_end(&mut session);
        assert!(finished.success, "setup transaction failed");
        let created = finished.created_address.map(|created| format!("0x{}", hex_lower(created.as_slice())));
        assert_eq!(json!(created), setup["trace"]["to"], "setup created address");
    }
    let breakpoint = &setup["breakpoint"];
    let (_, line) = session
        .break_at_line(breakpoint["source"].as_str().unwrap(), breakpoint["line"].as_u64().unwrap() as usize, false, None)
        .expect("break_at_line");
    assert_eq!(line, breakpoint["line"].as_u64().unwrap() as usize, "breakpoint line");
    session.transact(request(&setup["trace"])).expect("trace transact");
    match session.run(StepMode::Run, 1, None).expect("run") {
        SessionEvent::Paused(view) => (session, *view),
        SessionEvent::Finished(finished) => panic!("trace finished before the breakpoint: {} gas", finished.gas_used),
    }
}

fn builtin_json(builtin: &assembly::Builtin) -> Value {
    json!({
        "name": builtin.name,
        "opcode": builtin.opcode,
        "inputs": builtin.inputs,
        "outputs": builtin.outputs,
        "summary": builtin.summary,
        "signature": builtin.signature(),
    })
}

fn node_json(node: &assembly::Node) -> Value {
    json!({
        "text": node.text(),
        "call": matches!(node, assembly::Node::Call { .. }),
        "name": node.value_name(),
    })
}

fn rows_json(rows: &[AsmRow]) -> Value {
    Value::Array(
        rows.iter()
            .map(|row| {
                json!({
                    "text": row.text.clone(),
                    "value": row.value.map(|value| value.to_string()),
                    "gas": row.gas,
                })
            })
            .collect(),
    )
}

/// The snapshot subset the reference records, plus the slots assembly can write.
fn state_json(session: &mut LiveSession, view: &SnapshotView, slots: &[U256]) -> Value {
    let mut storage = serde_json::Map::new();
    for slot in slots {
        let value = match session.state(StateCommand::ReadStorage { address: view.address, key: *slot }).expect("read storage") {
            CommandValue::Word(word) => word,
            _ => panic!("state command returned no word for slot {slot}"),
        };
        storage.insert(slot.to_string(), json!(value.to_string()));
    }
    json!({
        "address": hex_lower(view.address.as_slice()),
        "pc": view.pc,
        "gas_remaining": view.gas_remaining,
        "gas_used": view.gas_used,
        "stack": view.stack.iter().map(U256::to_string).collect::<Vec<_>>(),
        "memory_size": view.memory_size,
        "memory": hex_lower(&view.memory),
        "storage": Value::Object(storage),
    })
}

#[test]
fn builtin_table_matches_the_python_table() {
    let reference = reference();
    let table: Vec<Value> = assembly::builtin_table().iter().map(builtin_json).collect();
    assert_eq!(Value::Array(table), reference["builtins"], "builtin table");
    let listing: Vec<Value> = assembly::listing().iter().map(|builtin| builtin_json(builtin)).collect();
    assert_eq!(Value::Array(listing), reference["listing"], "help assembly listing");

    let blocked = reference["blocked"].as_array().expect("blocked list");
    assert!(blocked.len() >= 70, "blocked corpus shrank");
    let names: Vec<String> = assembly::blocked_names();
    let expected: Vec<String> = blocked.iter().map(|entry| entry["name"].as_str().unwrap().to_string()).collect();
    assert_eq!(names, expected, "blocked names and order");
    for entry in blocked {
        let name = entry["name"].as_str().unwrap();
        assert_eq!(assembly::blocked_reason(name), Some(entry["reason"].as_str().unwrap()), "blocked reason for {name}");
    }
    for name in ["add", "mstore", "keccak256", "sha3", "difficulty", "msize", "balanceOf"] {
        assert_eq!(assembly::blocked_reason(name), None, "{name} must not be blocked");
    }
}

#[test]
fn assembly_detection_matches_the_python_corpus() {
    let reference = reference();
    let heads = reference["builtin_heads"].as_array().expect("builtin head corpus");
    assert!(heads.len() >= 30, "has_builtin_head corpus shrank");
    for entry in heads {
        let line = entry["line"].as_str().unwrap();
        assert_eq!(assembly::has_builtin_head(line), entry["expected"].as_bool().unwrap(), "has_builtin_head({line:?})");
    }
    let lexed = reference["lexes"].as_array().expect("lexes corpus");
    assert!(lexed.len() >= 15, "lexes corpus shrank");
    for entry in lexed {
        let source = entry["source"].as_str().unwrap();
        assert_eq!(assembly::lexes(source), entry["expected"].as_bool().unwrap(), "lexes({source:?})");
    }
}

#[test]
fn parser_matches_the_python_transcripts() {
    let reference = reference();
    let parsed = reference["parsed"].as_array().expect("parse corpus");
    assert!(parsed.len() >= 35, "parse corpus shrank");
    for entry in parsed {
        let source = entry["source"].as_str().unwrap();
        match assembly::parse(source) {
            Ok(statements) => {
                assert!(entry["statements"].is_array(), "{source:?}: Python failed to parse");
                let ours: Vec<Value> = statements.iter().map(node_json).collect();
                assert_eq!(Value::Array(ours), entry["statements"], "parse({source:?})");
            }
            Err(error) => {
                assert!(entry["statements"].is_null(), "{source:?}: Python parsed, we failed with {error}");
                assert_eq!(error.message(), entry["error"].as_str().unwrap(), "parse({source:?}) error text");
            }
        }
    }
}

#[test]
fn assembly_programs_match_the_python_transcripts() {
    let reference = reference();
    let project = project();
    let slots: Vec<U256> = reference["slots"].as_array().unwrap().iter().map(decimal).collect();
    let pause = &reference["pause"];
    let programs = reference["programs"].as_array().expect("program corpus");
    assert!(programs.len() >= 20, "assembly corpus shrank");
    for program in programs {
        let name = program["name"].as_str().unwrap();
        let (mut session, view) = paused_session(&project, &reference);
        assert_eq!(state_json(&mut session, &view, &slots), *pause, "{name}: recorded pause differs");

        let source = program["source"].as_str().unwrap();
        let mut runner: Box<dyn AssemblyRunner> = Box::new(YulRunner::new());
        let result = runner.run(&mut session, source);
        match (&result, program["error"].as_str()) {
            (Ok(rows), None) => assert_eq!(rows_json(rows), program["rows"], "{name}: rows"),
            (Err(error), Some(expected)) => assert_eq!(error, expected, "{name}: error text"),
            _ => panic!("{name}: rows/error shape differs, got {result:?}"),
        }

        let after_view = session.snapshot().expect("snapshot after run");
        assert_eq!(state_json(&mut session, &after_view, &slots), program["after"], "{name}: state after run");
        run_to_end(&mut session);
    }
}
