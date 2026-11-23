//! Live-session smoke test: a real REVM run of WorkshopVault through the ported stop
//! policy, frames, backtrace and locals.

use std::collections::BTreeMap;

use chasm_debugger::artifact::{Artifact, Project};
use chasm_debugger::frames::FunctionIndex;
use chasm_debugger::locals::index::LocalsIndex;
use chasm_debugger::mapping::{LineIndex, PcMap};
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, TransactionRequest, DEFAULT_CALLER};
use revm::primitives::{Address, U256, keccak256};
use serde_json::Value;

fn hex_decode(text: &str) -> Vec<u8> {
    let text = text.strip_prefix("0x").unwrap_or(text);
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

struct Fixture {
    project: Project,
    artifact: Artifact,
    line_indexes: std::collections::HashMap<i64, LineIndex>,
}

fn workshop() -> Fixture {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let build_info: Value = serde_json::from_slice(&std::fs::read(root.join("examples/web-debugger/build-info.json")).unwrap()).unwrap();
    let mut asts: BTreeMap<String, Value> = BTreeMap::new();
    let mut sources: BTreeMap<String, chasm_debugger::artifact::SourceFile> = BTreeMap::new();
    let mut line_indexes = std::collections::HashMap::new();
    for (key, entry) in build_info["output"]["sources"].as_object().unwrap() {
        if let Some(ast) = entry.get("ast") {
            asts.insert(key.clone(), ast.clone());
        }
        let file_id = entry["id"].as_i64().unwrap();
        let content = build_info["input"]["sources"][key]["content"].as_str().unwrap().to_string();
        line_indexes.insert(file_id, LineIndex::new(&content));
        sources.insert(key.clone(), chasm_debugger::artifact::SourceFile { key: key.clone(), abs_path: key.clone(), text: content, file_id });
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
        method_identifiers: contract["evm"]["methodIdentifiers"]
            .as_object()
            .map(|methods| methods.iter().map(|(name, selector)| (name.clone(), selector.as_str().unwrap().to_string())).collect())
            .unwrap_or_default(),
        immutable_references: BTreeMap::new(),
        source_range: (-1, -1),
    };
    let mut artifacts = BTreeMap::new();
    artifacts.insert("WorkshopVault.sol:WorkshopVault".to_string(), artifact.clone());
    let project = Project::new(sources, artifacts, asts, "0.8.28".to_string());
    Fixture { project, artifact, line_indexes }
}

fn mapping_slot(owner: Address, slot: u64) -> U256 {
    let mut buffer = [0u8; 64];
    buffer[12..32].copy_from_slice(owner.as_slice());
    buffer[56..64].copy_from_slice(&slot.to_be_bytes());
    U256::from_be_bytes(keccak256(buffer).0)
}

#[test]
fn a_workshop_vault_call_pauses_with_source_frames_and_locals() {
    let fixture = workshop();
    let target = Address::from_slice(&[0u8; 18].iter().chain([0x10, 0x00].iter()).copied().collect::<Vec<_>>());
    let caller = DEFAULT_CALLER;
    let balance_slot = mapping_slot(caller, 1);

    let mut vault = AccountSpec::new(target, fixture.artifact.deployed_bytecode.clone());
    vault.storage.push((U256::ZERO, U256::from(0))); // owner + feeBps (packed, feeBps = 0)
    vault.storage.push((balance_slot, U256::from(100u64)));
    vault.storage.push((U256::from(2u64), U256::from(100u64))); // total
    let mut caller_account = AccountSpec::new(caller, Vec::<u8>::new());
    caller_account.balance = U256::MAX;

    let mut session = LiveSession::new(fixture.project.clone(), vec![vault, caller_account], true);
    let selector = fixture.artifact.method_identifiers.get("withdraw(uint256)").expect("selector").clone();
    let mut data = hex_decode(&selector);
    data.extend([0u8; 31]);
    data.push(1); // withdraw(1)
    session.transact(TransactionRequest::call(caller, target, data)).expect("transact");

    let mut paused = None;
    for _ in 0..10_000 {
        match session.run(StepMode::Step, 1, None).expect("run") {
            SessionEvent::Paused(view) => {
                if view.has_source() && view.contract_name.as_deref() == Some("WorkshopVault") {
                    paused = Some(*view);
                    break;
                }
            }
            SessionEvent::Finished(finished) => panic!("finished without a source stop: {finished:?}"),
        }
    }
    let view = paused.expect("a source stop");
    assert_eq!(view.source_key.as_deref(), Some("WorkshopVault.sol"));
    assert!(view.line > 0, "line {}", view.line);
    assert!(!view.backtrace.is_empty(), "backtrace");
    assert_eq!(view.backtrace.last().map(|row| row.kind.as_str()), Some("evm"));
    assert!(view.function.is_some() || !view.locals.is_empty(), "function/locals");

    let finished = match session.run(StepMode::Run, 1, None).expect("continue") {
        SessionEvent::Finished(finished) => finished,
        SessionEvent::Paused(view) => panic!("unexpected pause at pc {} line {}", view.pc, view.line),
    };
    assert!(finished.success, "call failed: {finished:?}");
    assert_eq!(finished.storage_at(target, balance_slot), U256::from(99u64), "balance after withdraw(1)");
}

#[test]
fn frame_index_and_pc_map_agree_with_the_artifact() {
    let fixture = workshop();
    let functions = FunctionIndex::new(&fixture.project.asts);
    let map = PcMap::new(&fixture.artifact.deployed_bytecode, &fixture.artifact.deployed_source_map, &fixture.line_indexes);
    let withdraw = functions.find("WorkshopVault.withdraw")[0];
    let line_index = fixture.line_indexes.get(&withdraw.file_id).expect("line index");
    let (line, _) = line_index.line_col(withdraw.start);
    let line = map.nearest_executable_line(withdraw.file_id, line).expect("a line with code");
    let pc = map.first_pc_for_line(withdraw.file_id, line).expect("a pc for the line");
    let location = map.at(pc).expect("location");
    assert_eq!(location.file_id, withdraw.file_id);
    let locals = LocalsIndex::new(&fixture.project.asts);
    assert!(locals.for_function(withdraw.ast_id).is_some());
}
