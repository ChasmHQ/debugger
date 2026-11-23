//! Differential live-session gate: the same WorkshopVault call, pause by pause, against
//! the transcript recorded from the Python session.

use std::collections::BTreeMap;

use chasm_debugger::artifact::{Artifact, Project, SourceFile};
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, TransactionRequest};
use revm::primitives::{Address, U256};
use serde_json::{Value, json};

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/live.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse live.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    let text = text.strip_prefix("0x").unwrap_or(text);
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

fn hex_lower(bytes: &[u8]) -> String {
    chasm_debugger::artifact::hex_lower(bytes)
}

fn address(text: &str) -> Address {
    let bytes = hex_decode(text);
    Address::from_slice(&bytes)
}

fn workshop() -> (Project, Artifact) {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let build_info: Value = serde_json::from_slice(&std::fs::read(root.join("examples/web-debugger/build-info.json")).unwrap()).unwrap();
    let mut asts: BTreeMap<String, Value> = BTreeMap::new();
    let mut sources: BTreeMap<String, SourceFile> = BTreeMap::new();
    for (key, entry) in build_info["output"]["sources"].as_object().unwrap() {
        if let Some(ast) = entry.get("ast") {
            asts.insert(key.clone(), ast.clone());
        }
        let file_id = entry["id"].as_i64().unwrap();
        let content = build_info["input"]["sources"][key]["content"].as_str().unwrap().to_string();
        sources.insert(key.clone(), SourceFile { key: key.clone(), abs_path: key.clone(), text: content, file_id });
    }
    let contract = &build_info["output"]["contracts"]["WorkshopVault.sol"]["WorkshopVault"];
    let artifact = Artifact {
        name: "WorkshopVault".to_string(),
        source_key: "WorkshopVault.sol".to_string(),
        abi: Vec::new(),
        bytecode: Vec::new(),
        deployed_bytecode: hex_decode(contract["evm"]["deployedBytecode"]["object"].as_str().unwrap()),
        source_map: String::new(),
        deployed_source_map: contract["evm"]["deployedBytecode"]["sourceMap"].as_str().unwrap().to_string(),
        storage_layout: Value::Null,
        method_identifiers: BTreeMap::new(),
        immutable_references: BTreeMap::new(),
        source_range: (-1, -1),
    };
    let mut artifacts = BTreeMap::new();
    artifacts.insert("WorkshopVault.sol:WorkshopVault".to_string(), artifact.clone());
    (Project::new(sources, artifacts, asts, "0.8.28".to_string()), artifact)
}

fn function_json(function: Option<&chasm_debugger::frames::FunctionInfo>) -> Value {
    match function {
        None => Value::Null,
        Some(function) => json!({
            "name": function.name,
            "kind": function.kind,
            "contract": function.contract,
            "display_name": function.display_name(),
            "signature": function.signature(),
            "ast_id": function.ast_id,
        }),
    }
}

fn locals_json(locals: &[chasm_debugger::locals::values::LocalValue]) -> Value {
    Value::Array(
        locals
            .iter()
            .map(|value| {
                json!({
                    "name": value.name,
                    "type_label": value.type_label,
                    "display": value.display,
                    "available": value.available,
                    "reason": value.reason,
                    "kind": value.kind,
                    "abi_type": value.abi_type,
                    "position": value.position,
                    "writable": value.writable,
                    "bindable": value.bindable(),
                })
            })
            .collect(),
    )
}

fn backtrace_json(rows: &[chasm_debugger::session::frames::BacktraceRow]) -> Value {
    Value::Array(
        rows.iter()
            .map(|row| {
                json!({
                    "index": row.index,
                    "name": row.name,
                    "line": row.line,
                    "pc": row.pc,
                    "kind": row.kind,
                    "detail": row.detail,
                    "address": hex_lower(row.address.as_slice()),
                    "evm_index": row.evm_index,
                    "internal_index": row.internal_index,
                    "source_key": row.source_key,
                    "render": row.render(),
                })
            })
            .collect(),
    )
}

fn view_json(view: &chasm_debugger::session::evm::SnapshotView) -> Value {
    json!({
        "step": view.step,
        "pc": view.pc,
        "opcode": view.opcode,
        "mnemonic": view.mnemonic,
        "depth": view.depth,
        "gas_remaining": view.gas_remaining,
        "gas_used": view.gas_used,
        "gas_limit": view.gas_limit,
        "gas_refund": view.gas_refund,
        "address": hex_lower(view.address.as_slice()),
        "code_address": hex_lower(view.code_address.as_slice()),
        "sender": hex_lower(view.sender.as_slice()),
        "value": view.value.to_string(),
        "calldata": hex_lower(&view.calldata),
        "is_static": view.is_static,
        "stack": view.stack.iter().map(U256::to_string).collect::<Vec<_>>(),
        "memory_size": view.memory_size,
        "memory": hex_lower(&view.memory),
        "contract_name": view.contract_name,
        "source_key": view.source_key,
        "file_id": view.file_id,
        "line": view.line,
        "col": view.col,
        "end_line": view.end_line,
        "jump": view.jump,
        "function": function_json(view.function.as_ref()),
        "backtrace": backtrace_json(&view.backtrace),
        "locals": locals_json(&view.locals),
        "stop_reason": view.stop_reason,
        "annotation": view.annotation,
        "hit_breakpoints": view.hit_breakpoints,
    })
}

fn short(value: &Value) -> String {
    let text = value.to_string();
    if text.len() > 900 { format!("{}…", &text[..900]) } else { text }
}

fn decimal(value: &Value) -> U256 {
    U256::from_str_radix(value.as_str().unwrap(), 10).unwrap()
}

fn run_scenario(scenario: &Value, target: Address, caller: Address) {
    let name = scenario["name"].as_str().unwrap();
    let (project, artifact) = workshop();
    let vault = AccountSpec::new(target, artifact.deployed_bytecode.clone());
    let mut caller_account = AccountSpec::new(caller, Vec::<u8>::new());
    caller_account.balance = U256::MAX;

    let mut session = LiveSession::new(project, vec![vault, caller_account], true);
    // Seed storage through the engine, as the Python harness does; this also warms the
    // slots, which the gas numbers in the transcript reflect.
    for slot in scenario["storage"].as_array().unwrap() {
        let key = U256::from_str_radix(slot["slot"].as_str().unwrap(), 10).unwrap();
        session
            .state(chasm_revm_core::StateCommand::WriteStorage { address: target, key, value: decimal(&slot["value"]) })
            .expect("seed storage");
    }
    let mut transaction = TransactionRequest::call(caller, target, hex_decode(scenario["data"].as_str().unwrap()));
    transaction.gas_limit = 30_000_000;
    session.transact(transaction).expect("transact");

    let modes: Vec<StepMode> = std::iter::once(StepMode::Run)
        .chain(scenario["modes"].as_array().unwrap().iter().map(|mode| StepMode::parse(mode.as_str().unwrap()).unwrap()))
        .collect();
    let mut ours = Vec::new();
    let mut finished = None;
    for mode in modes {
        match session.run(mode, 1, None).expect("run") {
            SessionEvent::Paused(view) => ours.push(*view),
            SessionEvent::Finished(result) => {
                finished = Some(result);
                break;
            }
        }
    }
    if finished.is_none() {
        // The transcript ends at a pause; finish the transaction to compare its outcome.
        if let SessionEvent::Finished(result) = session.run(StepMode::Run, 1, None).expect("run to the end") {
            finished = Some(result);
        }
    }

    let expected = scenario["pauses"].as_array().unwrap();
    let summary: Vec<(usize, usize, String)> = ours.iter().map(|view| (view.pc, view.line, view.stop_reason.clone())).collect();
    assert_eq!(ours.len(), expected.len(), "{name}: pause count; got {summary:?}");
    for (index, (view, expected)) in ours.iter().zip(expected).enumerate() {
        let ours = view_json(view);
        if ours != *expected {
            let mut diffs = Vec::new();
            for (key, ours_value) in ours.as_object().unwrap() {
                if expected.get(key) != Some(ours_value) {
                    diffs.push(format!("{key}: {} != {}", short(ours_value), short(&expected[key])));
                }
            }
            panic!("{name}: pause {index} differs: {}", diffs.join(" | "));
        }
    }
    let finished = finished.unwrap_or_else(|| panic!("{name}: the session did not finish"));
    assert_eq!(Some(finished.success), scenario["success"].as_bool(), "{name}: success");
    assert_eq!(Some(finished.gas_used), scenario["gas_used"].as_u64(), "{name}: gas used");
}

#[test]
fn live_sessions_match_the_python_transcripts() {
    let reference = reference();
    let target = address(reference["target"].as_str().unwrap());
    let caller = address(reference["caller"].as_str().unwrap());
    for scenario in reference["scenarios"].as_array().unwrap() {
        run_scenario(scenario, target, caller);
    }
}
