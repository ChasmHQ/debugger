//! Differential gate for the Solidity evaluator: the same Bank/Callee stop, the same
//! expressions compiled with the same solc, against
//! `tests/parity/reference/evaluator.json` (`tests/parity/gen_evaluator_reference.py`).

use chasm_debugger::evaluate::evaluator::{EvalError, Evaluator};
use chasm_debugger::evaluate::host::evaluate_in_session;
use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, TransactionRequest};
use revm::primitives::{Bytes, U256};
use serde_json::{Value, json};

mod common;
use common::*;

fn parity_dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference")
}

fn hex(bytes: &[u8]) -> String {
    format!("0x{}", hex_lower(bytes))
}

/// Python's `jsonable`: an int is a decimal string, bytes are hex, a bool stays a bool.
fn value_json(value: &chasm_debugger::evaluate::EvalValue) -> Value {
    use chasm_debugger::evaluate::EvalValue;
    match value {
        EvalValue::Bool(flag) => json!(flag),
        EvalValue::Text(text) => json!(text),
        EvalValue::Bytes(bytes) => json!(format!("0x{}", hex_lower(bytes))),
        EvalValue::Int(number) => json!(number.to_string()),
        EvalValue::Word(word) => json!(word.to_string()),
        EvalValue::Negative(word) => json!(format!("-{word}")),
        EvalValue::List(items) => Value::Array(items.iter().map(value_json).collect()),
    }
}

#[test]
fn evaluated_expressions_match_the_python_solc_session() {
    let reference: Value = serde_json::from_slice(&std::fs::read(parity_dir().join("evaluator.json")).expect("read evaluator.json")).unwrap();
    let project = load_build_info(&parity_dir().join("bank-build-info.json")).expect("load build-info");
    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project.clone(), accounts, false);
    session.armed = true;

    // The same two creates the generator runs.
    let reference_flow: Value = serde_json::from_slice(&std::fs::read(parity_dir().join("flow.json")).unwrap()).unwrap();
    let setup = &reference_flow["scenarios"][3]["setup"];
    let bank_address = address(reference["stop"]["address"].as_str().unwrap());
    for (index, request) in setup.as_array().unwrap().iter().enumerate() {
        let _ = index;
        let data = hex_decode(request["data"].as_str().unwrap());
        session.transact(TransactionRequest::create(DEFAULT_CALLER, data)).unwrap();
        let SessionEvent::Finished(finished) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("setup paused") };
        assert!(finished.success, "setup create failed");
    }

    // Break inside `_credit` and start the deposit, paused as the generator is.
    session.break_at_line("Bank.sol", 46, false, None).unwrap();
    let deposit = hex_decode(reference["stop"]["calldata"].as_str().unwrap());
    let mut transaction = TransactionRequest::call(DEFAULT_CALLER, bank_address, deposit);
    transaction.value = U256::from(100u8);
    transaction.gas_limit = 30_000_000;
    session.transact(transaction).unwrap();
    let SessionEvent::Paused(stop) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("did not stop") };
    assert_eq!(view_json(&stop), reference["stop"], "stop");

    let mut evaluator = Evaluator::new(project.clone());
    let expected_bindings: Vec<String> = reference["bindings"].as_array().unwrap().iter().map(|name| name.as_str().unwrap().to_string()).collect();
    let actual_bindings: Vec<String> = session.local_values(None, None).unwrap().iter().map(|local| local.name.clone()).collect();
    assert_eq!(actual_bindings, expected_bindings, "frame locals");

    for case in reference["cases"].as_array().unwrap() {
        let expression = case["expression"].as_str().unwrap();
        let ours = match evaluate_in_session(&mut session, &mut evaluator, expression, false, None, None) {
            Ok(result) => json!({"result": {
                "expression": result.expression,
                "type_name": result.type_name,
                "abi_type": result.abi_type,
                "value": value_json(result.value.as_ref().unwrap()),
                "display": result.display,
                "raw": hex(&result.raw),
                "gas_used": result.gas_used.to_string(),
                "kept": result.kept,
                "void": result.void,
            }}),
            Err(error) => json!({"error": error}),
        };
        let expected = if let Some(result) = case.get("result") { json!({"result": result}) } else { json!({"error": case["error"]}) };
        assert_eq!(ours, expected, "expression {expression}");

        // `ptype` asks the same inference without running the code.
        let type_of = {
            let locals = session.local_values(None, None).unwrap();
            let index = session.frames().len() - 1;
            let frame = &session.frames()[index];
            let artifact = frame.artifact_name.as_ref().and_then(|name| project.artifacts.values().find(|artifact| &artifact.name == name));
            let calldata = frame.calldata.clone();
            let native = chasm_debugger::evaluate::evaluator::EvalFrame { artifact, calldata: &calldata, sender: frame.sender, value: frame.value };
            let bindings = chasm_debugger::evaluate::host::available_locals(&locals);
            let raw = session.engine().snapshot().unwrap();
            let host = chasm_debugger::evaluate::host::EngineHost { engine: session.engine(), sender: frame.sender, value: frame.value, gas_remaining: raw.gas_remaining };
            evaluator.type_of(&host, &native, expression, &bindings).map_err(|EvalError(error)| error)
        };
        match (type_of, case.get("type_of").and_then(Value::as_str)) {
            (Ok(ours), Some(expected)) => assert_eq!(ours, expected, "type_of {expression}"),
            (Err(ours), None) => assert_eq!(json!(ours), case["type_of_error"], "type_of error {expression}"),
            (ours, expected) => panic!("type_of {expression}: {ours:?} vs {expected:?}"),
        }
        assert_eq!(json!(evaluator.compile_count), case["compile_count"], "compile count after {expression}");
    }

    // A kept statement commits and the storage it changed reads back.
    let keep = evaluate_in_session(&mut session, &mut evaluator, "balances[msg.sender] += 1;", true, None, None).unwrap();
    assert_eq!(keep.display, reference["keep"]["display"], "keep display");
    assert_eq!(keep.void, reference["keep"]["void"].as_bool().unwrap(), "keep void");
    assert_eq!(json!(keep.gas_used.to_string()), reference["keep"]["gas_used"], "keep gas");
    let mut caller_bytes = [0u8; 20];
    caller_bytes.copy_from_slice(DEFAULT_CALLER.as_slice());
    let key = chasm_debugger::abi::encode(
        &[chasm_debugger::abi::AbiType::Address, chasm_debugger::abi::AbiType::Uint(256)],
        &[chasm_debugger::abi::AbiValue::Address(caller_bytes), chasm_debugger::abi::AbiValue::Uint(U256::from(2u8))],
    )
    .unwrap();
    let slot = U256::from_be_slice(revm::primitives::keccak256(&key).as_slice());
    let balance = session.read_storage_at(slot, Some(bank_address), None).unwrap();
    assert_eq!(json!(balance.to_string()), reference["keep"]["balance"], "storage after keep");

    // `want_bool`, as a breakpoint condition reads it.
    for case in reference["conditions"].as_array().unwrap() {
        let expression = case["expression"].as_str().unwrap();
        let holds = condition(&mut session, &mut evaluator, expression);
        match (holds, case.get("holds").and_then(Value::as_bool)) {
            (Ok(ours), Some(expected)) => assert_eq!(ours, expected, "condition {expression}"),
            (Err(ours), None) => assert_eq!(json!(ours), case["error"], "condition error {expression}"),
            (ours, expected) => panic!("condition {expression}: {ours:?} vs {expected:?}"),
        }
    }
    assert_eq!(json!(evaluator.compile_count), reference["compile_count"], "final compile count");

    // Finish the transaction so the session is not left paused.
    loop {
        match session.run(StepMode::Run, 1, None).unwrap() {
            SessionEvent::Finished(finished) => {
                assert_eq!(Some(finished.success), reference["success"].as_bool());
                break;
            }
            SessionEvent::Paused(_) => {}
        }
    }

}

fn condition(session: &mut LiveSession, evaluator: &mut Evaluator, expression: &str) -> Result<bool, String> {
    let locals = session.local_values(None, None)?;
    let index = session.frames().len().checked_sub(1).ok_or("no frame")?;
    let frame = &session.frames()[index];
    let artifact = frame.artifact_name.as_ref().and_then(|name| session.project().artifacts.values().find(|artifact| &artifact.name == name));
    let calldata = frame.calldata.clone();
    let native = chasm_debugger::evaluate::evaluator::EvalFrame { artifact, calldata: &calldata, sender: frame.sender, value: frame.value };
    let bindings = chasm_debugger::evaluate::host::available_locals(&locals);
    let raw = session.engine().snapshot().map_err(|error| error.to_string())?;
    let mut host = chasm_debugger::evaluate::host::EngineHost { engine: session.engine(), sender: frame.sender, value: frame.value, gas_remaining: raw.gas_remaining };
    match evaluator.evaluate(&mut host, &native, expression, false, true, &bindings).map_err(|EvalError(error)| error)? {
        chasm_debugger::evaluate::evaluator::EvalOutcome::Bool(holds) => Ok(holds),
        chasm_debugger::evaluate::evaluator::EvalOutcome::Result(result) => Ok(result.display == "true"),
    }
}
