//! Differential live-session gate: the same WorkshopVault call, pause by pause, against
//! the transcript recorded from the Python session.

use std::collections::BTreeMap;

use chasm_debugger::artifact::{Artifact, Project, SourceFile};
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, TransactionRequest};
use revm::primitives::{Address, U256};
use serde_json::Value;

mod common;
use common::*;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/live.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse live.json")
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
