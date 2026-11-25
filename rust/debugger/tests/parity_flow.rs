//! Differential multi-contract gate: Bank and Callee created on a fresh chain, then a
//! traced transaction with breakpoints and watchpoints, against the transcript recorded
//! from the Python session (`tests/parity/gen_flow_reference.py`).

use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent, SnapshotView};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, Finished, TransactionRequest};
use revm::primitives::{Bytes, U256};
use serde_json::{Value, json};

mod common;
use common::*;

fn parity_dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference")
}

fn reference() -> Value {
    serde_json::from_slice(&std::fs::read(parity_dir().join("flow.json")).expect("read flow.json")).expect("parse flow.json")
}

fn new_session() -> LiveSession {
    let project = load_build_info(&parity_dir().join("bank-build-info.json")).expect("load build-info");
    // The accounts Python's `RevmChain()` starts with.
    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project, accounts, false);
    session.armed = true;
    session
}

struct Traced {
    modes: Vec<String>,
    pauses: Vec<SnapshotView>,
    finished: Finished,
}

fn drive(session: &mut LiveSession, request: &Value, modes: &[Value]) -> Traced {
    let data = hex_decode(request["data"].as_str().unwrap());
    let mut transaction = match request["to"].as_str() {
        Some(to) => TransactionRequest::call(DEFAULT_CALLER, address(to), data.clone()),
        None => TransactionRequest::create(DEFAULT_CALLER, data.clone()),
    };
    transaction.gas_limit = 30_000_000;
    transaction.value = decimal(&request["value"]);
    session.transact(transaction).expect("transact");
    let mut pauses = Vec::new();
    let mut issued = Vec::new();
    let mut event = session.run(StepMode::Run, 1, None).expect("run");
    let mut recording = true;
    let finished = loop {
        match event {
            SessionEvent::Finished(finished) => break finished,
            SessionEvent::Paused(view) => {
                if recording {
                    pauses.push(*view);
                }
                let mode = match modes.get(issued.len()).filter(|_| recording) {
                    Some(mode) => {
                        let mode = mode.as_str().unwrap().to_string();
                        issued.push(mode.clone());
                        StepMode::parse(&mode).unwrap()
                    }
                    // Out of scripted modes: run to the end without recording more.
                    None => {
                        recording = false;
                        StepMode::Run
                    }
                };
                event = session.run(mode, 1, None).expect("run");
            }
        }
    };
    if request["to"].is_null() && finished.success {
        if let Some(created) = finished.created_address {
            session.record_deployment(&data, created);
        }
    }
    Traced { modes: issued, pauses, finished }
}

fn apply_op(session: &mut LiveSession, op: &Value) -> Value {
    let temporary = op["temporary"].as_bool().unwrap_or(false);
    let pcs_of = |session: &LiveSession, number: u64| -> Vec<usize> { session.breakpoints.breakpoints()[&number].pcs.iter().copied().collect() };
    match op["op"].as_str().unwrap() {
        "line" => {
            let (number, line) = session.break_at_line(op["source"].as_str().unwrap(), op["line"].as_u64().unwrap() as usize, temporary, None).unwrap();
            json!({"number": number, "line": line, "pcs": pcs_of(session, number)})
        }
        "function" => {
            let (number, line) = session.break_at_function(op["name"].as_str().unwrap(), temporary, None).unwrap();
            json!({"number": number, "line": line, "pcs": pcs_of(session, number)})
        }
        "opcode" => json!({"number": session.break_at_opcode(op["mnemonic"].as_str().unwrap(), temporary, None)}),
        "pc" => json!({"number": session.break_at_pc(op["pc"].as_u64().unwrap() as usize, temporary, None)}),
        "ignore" => {
            session.breakpoints.breakpoint_mut(op["number"].as_u64().unwrap()).unwrap().ignore_count = op["count"].as_u64().unwrap();
            json!({})
        }
        "watch_storage" => {
            let slot = decimal(&op["slot"]);
            let watched = op["address"].as_str().map(address);
            json!({"number": session.watch_storage(op["expression"].as_str().unwrap(), slot, watched, op["mode"].as_str().unwrap())})
        }
        "watch_memory" => json!({"number": session.watch_memory(op["expression"].as_str().unwrap(), op["offset"].as_u64().unwrap(), op["size"].as_u64().unwrap())}),
        other => panic!("unknown op {other}"),
    }
}

fn compare_pauses(name: &str, ours: &[SnapshotView], expected: &[Value]) {
    let summary: Vec<(usize, usize, String)> = ours.iter().map(|view| (view.pc, view.line, view.stop_reason.clone())).collect();
    assert_eq!(ours.len(), expected.len(), "{name}: pause count; got {summary:?}");
    for (index, (view, expected)) in ours.iter().zip(expected).enumerate() {
        let ours = view_json(view);
        if ours != *expected {
            let diffs: Vec<String> = ours
                .as_object()
                .unwrap()
                .iter()
                .filter(|(key, value)| expected.get(*key) != Some(*value))
                .map(|(key, value)| format!("{key}: {} != {}", short(value), short(&expected[key])))
                .collect();
            panic!("{name}: pause {index} differs: {}", diffs.join(" | "));
        }
    }
}

fn run_scenario(scenario: &Value) {
    let name = scenario["name"].as_str().unwrap();
    let mut session = new_session();
    for (request, expected) in scenario["setup"].as_array().unwrap().iter().zip(scenario["setup_results"].as_array().unwrap()) {
        let traced = drive(&mut session, request, &[]);
        assert!(traced.pauses.is_empty() && traced.finished.success, "{name}: setup paused or failed");
        let created = traced.finished.created_address.map(|created| format!("0x{}", hex_lower(created.as_slice())));
        assert_eq!(json!(created), expected["created"], "{name}: setup created address");
        assert_eq!(Some(traced.finished.gas_used), expected["gas_used"].as_u64(), "{name}: setup gas");
    }
    for (op, expected) in scenario["ops"].as_array().unwrap().iter().zip(scenario["op_results"].as_array().unwrap()) {
        assert_eq!(apply_op(&mut session, op), *expected, "{name}: op {op}");
    }
    if scenario["opening"].as_bool().unwrap_or(false) {
        session.arm_opening_stop();
    }
    let traced = drive(&mut session, &scenario["trace"], scenario["modes"].as_array().unwrap());
    let expected = &scenario["traced"];
    compare_pauses(name, &traced.pauses, expected["pauses"].as_array().unwrap());
    assert_eq!(json!(traced.modes), expected["modes"], "{name}: modes issued");
    assert_eq!(Some(traced.finished.success), expected["success"].as_bool(), "{name}: success");
    assert_eq!(Some(traced.finished.gas_used), expected["gas_used"].as_u64(), "{name}: gas used");
    assert_eq!(hex_lower(&traced.finished.output), expected["output"].as_str().unwrap(), "{name}: output");
    let created = traced.finished.created_address.map(|created| format!("0x{}", hex_lower(created.as_slice())));
    assert_eq!(json!(created), expected["created"], "{name}: created");

    assert_eq!(json!(session.breakpoints.listing()), scenario["listing"], "{name}: listing");
    let watchpoints: Vec<Value> = session
        .breakpoints
        .watchpoints()
        .values()
        .map(|watchpoint| {
            json!({
                "number": watchpoint.number,
                "hit_count": watchpoint.hit_count,
                "old_value": watchpoint.old_value.map(|value| value.to_string()),
                "initialised": watchpoint.initialised,
            })
        })
        .collect();
    assert_eq!(json!(watchpoints), scenario["watchpoints"], "{name}: watchpoints");
    let breakpoints: Vec<Value> = session
        .breakpoints
        .breakpoints()
        .values()
        .map(|breakpoint| json!({"number": breakpoint.number, "hit_count": breakpoint.hit_count, "ignore_count": breakpoint.ignore_count}))
        .collect();
    assert_eq!(json!(breakpoints), scenario["breakpoints"], "{name}: breakpoints");
    let deployed: serde_json::Map<String, Value> = session.deployed.iter().map(|(address, name)| (format!("0x{}", hex_lower(address.as_slice())), json!(name))).collect();
    assert_eq!(Value::Object(deployed), scenario["deployed"], "{name}: deployed");
}

#[test]
fn multi_contract_sessions_match_the_python_transcripts() {
    let reference = reference();
    let scenarios = reference["scenarios"].as_array().unwrap();
    assert!(scenarios.len() >= 14, "flow corpus shrank");
    for scenario in scenarios {
        run_scenario(scenario);
    }
}
