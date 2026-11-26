//! Differential gate for opcode provenance and the `provenance`/`why` verbs.
//!
//! Replays `tests/parity/reference/provenance.json`
//! (`tests/parity/gen_provenance_reference.py`): the live Bank/Callee transcript with
//! recording enabled (steps, breakpoints, finish, stale records after `off`), the
//! restart that clears the records while keeping the flag, and the direct
//! event-sequence -> stored-records -> `why_stack` transcripts plus the recorder's
//! enabled/truncate/clear and `structlog` behaviour.

use chasm_debugger::commands::processor::{CommandEventRecord, CommandProcessor};
use chasm_debugger::commands::result::CommandResult;
use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent, SnapshotView};
use chasm_debugger::session::policy::StepMode;
use chasm_debugger::session::provenance::{Provenance, StepRecord, why_stack};
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, TransactionRequest};
use revm::primitives::{Bytes, U256};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

mod common;
use common::*;

fn parity_dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference")
}

fn reference() -> Value {
    serde_json::from_slice(&std::fs::read(parity_dir().join("provenance.json")).expect("read provenance.json")).expect("parse provenance.json")
}

fn new_session() -> LiveSession {
    let project = load_build_info(&parity_dir().join("bank-build-info.json")).expect("load build-info");
    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    LiveSession::new(project, accounts, false)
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

// ======================================================================
// serialisation mirroring the generator
// ======================================================================

fn record_json(record: &StepRecord) -> Value {
    json!({
        "step": record.step,
        "pc": record.pc,
        "opcode": record.opcode,
        "mnemonic": record.mnemonic,
        "depth": record.depth,
        "gas_before": record.gas_before,
        "gas_remaining": record.gas_remaining,
        "mem_size": record.mem_size,
        "before": record.before.iter().map(U256::to_string).collect::<Vec<_>>(),
        "after": record.after.iter().map(U256::to_string).collect::<Vec<_>>(),
    })
}

fn records_json(provenance: &Provenance) -> Value {
    Value::Array(provenance.records.iter().map(record_json).collect())
}

fn provenance_json(provenance: &Provenance) -> Value {
    json!({
        "enabled": provenance.enabled,
        "records": provenance.records.len(),
        "first": provenance.records.first().map(record_json),
        "last": provenance.records.last().map(record_json),
    })
}

/// `step|pc|opcode|mnemonic|depth|gas_before|gas_remaining|mem_size|before|after` per
/// record, newline-terminated, SHA-256 — the generator's canonical digest.
fn records_digest(provenance: &Provenance) -> String {
    let mut digest = Sha256::new();
    for record in &provenance.records {
        let line = format!(
            "{}|{}|{}|{}|{}|{}|{}|{}|{}|{}\n",
            record.step,
            record.pc,
            record.opcode,
            record.mnemonic,
            record.depth,
            record.gas_before,
            record.gas_remaining,
            record.mem_size,
            record.before.iter().map(U256::to_string).collect::<Vec<_>>().join(","),
            record.after.iter().map(U256::to_string).collect::<Vec<_>>().join(","),
        );
        digest.update(line.as_bytes());
    }
    format!("{:x}", digest.finalize())
}

fn event_json(result: &CommandResult) -> Value {
    let Some(event) = result.event.as_ref() else {
        return Value::Null;
    };
    match event.downcast_ref::<CommandEventRecord>() {
        Some(CommandEventRecord::Paused(view)) => json!({"kind": "paused", "snapshot": view_json(view)}),
        Some(CommandEventRecord::Finished { ok, error }) => json!({"kind": "finished", "ok": ok, "error": error}),
        None => panic!("CommandResult carried an unknown event"),
    }
}

fn assert_json(name: &str, what: &str, ours: &Value, expected: &Value) {
    if ours != expected {
        panic!("{name}: {what}\n  ours: {}\n  reference: {}", short(ours), short(expected));
    }
}

// ======================================================================
// the live and restart transcripts
// ======================================================================

fn run_commands(name: &str, processor: &mut CommandProcessor, commands: &[Value]) {
    for record in commands {
        let line = record["command"].as_str().unwrap();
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
            processor.session.detach();
            panic!("{name}: command {line:?}\n  ours: {}\n  reference: {}", short(&actual), short(&record["result"]));
        }
        let snapshot = view_json_opt(processor.session.last_snapshot.as_ref());
        if snapshot != record["snapshot"] {
            processor.session.detach();
            panic!("{name}: snapshot after {line:?}\n  ours: {}\n  reference: {}", short(&snapshot), short(&record["snapshot"]));
        }
        let provenance = provenance_json(&processor.session.provenance);
        if provenance != record["provenance"] {
            processor.session.detach();
            panic!("{name}: provenance after {line:?}\n  ours: {}\n  reference: {}", short(&provenance), short(&record["provenance"]));
        }
        if records_digest(&processor.session.provenance) != record["digest"].as_str().unwrap() {
            processor.session.detach();
            panic!("{name}: record digest after {line:?}\n  ours: {}\n  reference: {}", records_digest(&processor.session.provenance), record["digest"]);
        }
    }
}

fn view_json_opt(view: Option<&SnapshotView>) -> Value {
    match view {
        None => Value::Null,
        Some(view) => view_json(view),
    }
}

fn check_final(name: &str, processor: &CommandProcessor, expected: &Value) {
    assert_json(name, "final provenance", &provenance_json(&processor.session.provenance), &expected["provenance"]);
    assert_eq!(records_digest(&processor.session.provenance), expected["digest"].as_str().unwrap(), "{name}: final record digest");
    let run_finished = processor.session.finished.is_some() && !processor.session.is_paused();
    assert_eq!(json!(run_finished), expected["finished"], "{name}: finished");
    assert_json(name, "final snapshot", &view_json_opt(processor.session.last_snapshot.as_ref()), &expected["last_snapshot"]);
}

fn run_live(live: &Value) {
    let name = "live";
    let mut session = new_session();
    for request in live["setup"].as_array().unwrap() {
        drive_setup(&mut session, request);
    }
    for function in live["breakpoints"].as_array().unwrap() {
        session.break_at_function(function.as_str().unwrap(), false, None).expect("break_at_function");
    }
    session.transact(transaction(&live["trace"])).expect("trace transact");
    let first = session.run(StepMode::Run, 1, None).expect("first run");
    assert!(matches!(first, SessionEvent::Paused(_)), "{name}: first event was not a pause");

    let mut processor = CommandProcessor::new(session);
    run_commands(name, &mut processor, live["commands"].as_array().unwrap());
    check_final(name, &processor, &live["final"]);

    // -- restart: records dropped, enabled flag survives ---------------------
    let restart = &live["restart"];
    processor.session.restart_state(restart["stop_at_start"].as_bool().unwrap_or(false));
    processor.session.transact(transaction(&restart["trace"])).expect("restart transact");
    let event = processor.session.run(StepMode::Run, 1, None).expect("restart run");
    assert!(matches!(event, SessionEvent::Paused(_)), "restart: first event was not a pause");
    run_commands("restart", &mut processor, restart["commands"].as_array().unwrap());
    check_final("restart", &processor, &restart["final"]);
    processor.session.detach();
}

// ======================================================================
// direct recorder and slice transcripts
// ======================================================================

fn decimal_stack(value: &Value) -> Vec<U256> {
    value.as_array().unwrap().iter().map(|word| U256::from_str_radix(word.as_str().unwrap(), 10).unwrap()).collect()
}

fn record_event(provenance: &mut Provenance, event: &Value) {
    provenance.record(
        event["step"].as_u64().unwrap(),
        event["pc"].as_u64().unwrap() as usize,
        event["opcode"].as_u64().unwrap() as u8,
        event["mnemonic"].as_str().unwrap().to_string(),
        event["depth"].as_u64().unwrap() as usize,
        event["gas_before"].as_u64().unwrap(),
        event["gas_remaining"].as_u64().unwrap(),
        event["mem_size"].as_u64().unwrap() as usize,
        decimal_stack(&event["before"]),
        decimal_stack(&event["after"]),
    );
}

fn check_recorder(direct: &Value) {
    let recorder = &direct["recorder"];
    let events = direct["sequences"][0]["events"].as_array().unwrap();
    let mut provenance = Provenance::new();
    assert_json("recorder", "disabled", &provenance_json(&provenance), &recorder["disabled"]);
    for event in events {
        record_event(&mut provenance, event);
    }
    assert_json("recorder", "disabled after record", &provenance_json(&provenance), &recorder["disabled_after_record"]);

    provenance.enabled = true;
    for event in events {
        record_event(&mut provenance, event);
    }
    assert_json("recorder", "after record", &provenance_json(&provenance), &recorder["after_record"]);
    assert_json("recorder", "recorded", &records_json(&provenance), &recorder["recorded"]);

    for window in recorder["structlog"].as_array().unwrap() {
        let offset = window["offset"].as_u64().unwrap() as usize;
        let limit = window["limit"].as_u64().unwrap() as usize;
        assert_json(&format!("structlog({offset}, {limit})"), "rows", &provenance.structlog(offset, limit), &window["result"]);
    }

    provenance.truncate(3);
    assert_json("recorder", "truncated", &provenance_json(&provenance), &recorder["truncated"]);
    provenance.clear();
    assert_json("recorder", "cleared", &provenance_json(&provenance), &recorder["cleared"]);
}

fn check_sequences(direct: &Value) {
    for sequence in direct["sequences"].as_array().unwrap() {
        let name = sequence["name"].as_str().unwrap();
        let mut provenance = Provenance::new();
        provenance.enabled = true;
        for event in sequence["events"].as_array().unwrap() {
            record_event(&mut provenance, event);
        }
        assert_json(name, "recorded", &records_json(&provenance), &sequence["recorded"]);
        for query in sequence["queries"].as_array().unwrap() {
            let depth = query["depth"].as_u64().unwrap() as usize;
            let stack = decimal_stack(&query["stack"]);
            let index = query["index"].as_i64().unwrap();
            let result = why_stack(&provenance.records, depth, &stack, index);
            assert_json(name, &format!("why depth {depth} index {index}"), &result.as_json(), &query["result"]);
        }
    }
}

#[test]
fn provenance_matches_the_python_reference() {
    let reference = reference();
    run_live(&reference["live"]);
    check_recorder(&reference["direct"]);
    check_sequences(&reference["direct"]);
}
