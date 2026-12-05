//! Differential replay of session frame transitions, the backtrace and breakpoint hits.

use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;

use chasm_debugger::artifact::Artifact;
use chasm_debugger::breakpoints::BreakpointSet;
use chasm_debugger::frames::FunctionIndex;
use chasm_debugger::locals::index::{LocalsIndex, declaration_pcs};
use chasm_debugger::mapping::{LineIndex, PcMap};
use chasm_debugger::session::frames::{EvmFrameState, InternalFrame, RawStep, SlotPositions, advance_internal, breakpoint_hits, build_backtrace};
use revm::primitives::{Address, U256};
use serde_json::{Value, json};

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/session.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse session.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    let text = text.strip_prefix("0x").unwrap_or(text);
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

fn address(text: &str) -> Address {
    let bytes = hex_decode(text);
    Address::from_slice(&bytes)
}

struct Workshop {
    artifact: Artifact,
    line_indexes: HashMap<i64, LineIndex>,
    functions: FunctionIndex,
    locals: LocalsIndex,
    declarations: BTreeMap<usize, chasm_debugger::locals::index::LocalVar>,
}

fn workshop() -> Workshop {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let build_info: Value = serde_json::from_slice(&std::fs::read(root.join("examples/web-debugger/build-info.json")).unwrap()).unwrap();
    let mut asts = BTreeMap::new();
    let mut line_indexes = HashMap::new();
    for (key, entry) in build_info["output"]["sources"].as_object().unwrap() {
        if let Some(ast) = entry.get("ast") {
            asts.insert(key.clone(), ast.clone());
        }
        let file_id = entry["id"].as_i64().unwrap();
        let content = build_info["input"]["sources"][key]["content"].as_str().unwrap();
        line_indexes.insert(file_id, LineIndex::new(content));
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
    let functions = FunctionIndex::new(&asts);
    let locals = LocalsIndex::new(&asts);
    let pcmap = PcMap::new(&artifact.deployed_bytecode, &artifact.deployed_source_map, &line_indexes);
    let declarations = declaration_pcs(&pcmap, &locals);
    Workshop { artifact, line_indexes, functions, locals, declarations }
}

fn raw_step(value: &Value) -> RawStep {
    RawStep {
        pc: value["pc"].as_u64().unwrap() as usize,
        depth: value["depth"].as_u64().unwrap() as usize,
        address: address(value["address"].as_str().unwrap()),
        mnemonic: value["mnemonic"].as_str().unwrap().to_string(),
        stack_len: value["stack"].as_array().unwrap().len(),
        gas_used: value["gas_used"].as_u64().unwrap_or(0),
    }
}

fn internal_frame(workshop: &Workshop, value: &Value) -> InternalFrame {
    InternalFrame {
        function: value["ast_id"].as_i64().and_then(|ast_id| workshop.functions.by_ast_id(ast_id).cloned()),
        entry_pc: value["entry_pc"].as_u64().unwrap() as usize,
        call_site_pc: value["call_site_pc"].as_i64().unwrap_or(-1),
        return_pc: None,
        entry_sp: value["entry_sp"].as_i64(),
        slots: value["slots"].as_object().map(|slots| slots.iter().map(|(key, value)| (key.parse().unwrap(), value.as_i64().unwrap())).collect::<SlotPositions>()).unwrap_or_default(),
    }
}

fn internal_json(_workshop: &Workshop, internal: &InternalFrame) -> Value {
    json!({
        "ast_id": internal.function.as_ref().map(|function| function.ast_id),
        "name": internal.name(),
        "entry_pc": internal.entry_pc,
        "call_site_pc": internal.call_site_pc,
        "entry_sp": internal.entry_sp,
        "slots": internal.slots.iter().map(|(key, value)| (key.to_string(), json!(value))).collect::<serde_json::Map<_, _>>(),
    })
}

fn frame(workshop: &Workshop, pc: usize, internals: Vec<InternalFrame>) -> EvmFrameState {
    frame_at(workshop, Address::repeat_byte(0x11), pc, internals)
}

fn frame_at(workshop: &Workshop, address: Address, pc: usize, internals: Vec<InternalFrame>) -> EvmFrameState {
    EvmFrameState {
        depth: 0,
        address,
        code_address: address,
        sender: Address::ZERO,
        value: U256::ZERO,
        calldata: Vec::new(),
        is_static: false,
        is_create: false,
        kind: "call".to_string(),
        artifact_name: Some(workshop.artifact.name.clone()),
        artifact_source_key: Some(workshop.artifact.source_key.clone()),
        pc,
        pc_map: Some(Arc::new(PcMap::new(&workshop.artifact.deployed_bytecode, &workshop.artifact.deployed_source_map, &workshop.line_indexes))),
        decl_pcs: Arc::new(workshop.declarations.clone()),
        internal: internals,
    }
}

#[test]
fn frame_transitions_match_the_python_reference() {
    let workshop = workshop();
    for case in reference()["advance"].as_array().unwrap() {
        let steps = case["steps"].as_array().unwrap();
        let seeded: Vec<InternalFrame> = steps
            .first()
            .map(|step| step["before"].as_array().unwrap().iter().map(|value| internal_frame(&workshop, value)).collect())
            .unwrap_or_default();
        let mut frame = frame(&workshop, steps.first().map(|step| step["raw"]["pc"].as_u64().unwrap() as usize).unwrap_or(0), seeded);
        let mut previous = case["initial_previous"].as_object().map(|_| raw_step(&case["initial_previous"]));
        for (index, step) in steps.iter().enumerate() {
            let before: Vec<Value> = step["before"].as_array().unwrap().iter().map(|value| internal_frame(&workshop, value)).map(|internal| internal_json(&workshop, &internal)).collect();
            let ours: Vec<Value> = frame.internal.iter().map(|internal| internal_json(&workshop, internal)).collect();
            assert_eq!(ours, before, "{} step {index} before", case["label"]);
            let current = raw_step(&step["raw"]);
            advance_internal(std::slice::from_mut(&mut frame), previous.as_ref(), &current, &workshop.functions, &workshop.locals);
            let after: Vec<Value> = step["after"].as_array().unwrap().to_vec();
            let ours: Vec<Value> = frame.internal.iter().map(|internal| internal_json(&workshop, internal)).collect();
            assert_eq!(ours, after, "{} step {index} after", case["label"]);
            previous = Some(current);
        }
    }
}

#[test]
fn backtrace_matches_the_python_reference() {
    check_backtrace("backtrace");
}

#[test]
fn compiler_generated_frames_collapse_like_python() {
    check_backtrace("generated");
}

fn check_backtrace(key: &str) {
    let workshop = workshop();
    let reference_value = reference();
    let case = &reference_value[key]["case"];
    let frames: Vec<EvmFrameState> = case["frames"]
        .as_array()
        .unwrap()
        .iter()
        .map(|frame_case| {
            let internals = frame_case["internals"].as_array().unwrap().iter().map(|value| internal_frame(&workshop, value)).collect();
            frame_at(&workshop, address(case["address"].as_str().unwrap()), frame_case["pc"].as_u64().unwrap() as usize, internals)
        })
        .collect();
    let rows = build_backtrace(&frames, &workshop.functions);
    let ours: Vec<Value> = rows
        .iter()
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
        .collect();
    assert_eq!(Value::Array(ours), reference_value[key]["rows"], "{key}");
}

fn hex_lower(bytes: &[u8]) -> String {
    chasm_debugger::artifact::hex_lower(bytes)
}

#[test]
fn breakpoint_hits_match_the_python_reference() {
    let mut set = BreakpointSet::new();
    for setup in reference()["breakpoint_hits"]["setup"].as_array().unwrap() {
        match setup["kind"].as_str().unwrap() {
            "function" => {
                set.add_function(
                    setup["location"].as_str().unwrap(),
                    setup["file_id"].as_i64().unwrap(),
                    setup["line"].as_u64().unwrap() as usize,
                    setup["pcs"].as_array().unwrap().iter().map(|pc| pc.as_u64().unwrap() as usize),
                    setup["temporary"].as_bool().unwrap(),
                    setup["condition"].as_str().map(str::to_string),
                    setup["contract"].as_str().map(str::to_string),
                );
            }
            "line" => {
                let number = set.add_line(
                    setup["location"].as_str().unwrap(),
                    setup["file_id"].as_i64().unwrap(),
                    setup["line"].as_u64().unwrap() as usize,
                    setup["pcs"].as_array().unwrap().iter().map(|pc| pc.as_u64().unwrap() as usize),
                    setup["temporary"].as_bool().unwrap(),
                    setup["condition"].as_str().map(str::to_string),
                    setup["contract"].as_str().map(str::to_string),
                );
                if let Some(ignore) = setup["ignore"].as_u64() {
                    set.breakpoint_mut(number).unwrap().ignore_count = ignore;
                }
            }
            "pc" => {
                set.add_pc(setup["pc"].as_u64().unwrap() as usize, false, None);
            }
            other => panic!("unknown setup {other}"),
        }
    }
    let reference_value = reference();
    let case = &reference_value["breakpoint_hits"];
    let mut conditions = case["conditions"]
        .as_array()
        .unwrap()
        .iter()
        .map(|condition| {
            let text = condition.as_str().unwrap();
            match text.strip_prefix("ok:").unwrap_or("") {
                "true" => Ok(true),
                "false" => Ok(false),
                _ => Err(text.strip_prefix("error:").unwrap_or(text).to_string()),
            }
        })
        .collect::<Vec<Result<bool, String>>>()
        .into_iter();
    for (index, expected) in case["results"].as_array().unwrap().iter().enumerate() {
        let mut hook = |_condition: &str| conditions.next().unwrap_or(Ok(true));
        let hits = breakpoint_hits(&mut set, 100, "PUSH1", 0, 12, Some("WorkshopVault"), Some(&mut hook));
        let expected_hits: Vec<u64> = expected["hits"].as_array().unwrap().iter().map(|hit| hit.as_u64().unwrap()).collect();
        assert_eq!(hits, expected_hits, "hits {index}");
        let ours: Vec<Value> = set
            .breakpoints()
            .values()
            .map(|breakpoint| {
                json!({
                    "number": breakpoint.number,
                    "hit_count": breakpoint.hit_count,
                    "ignore_count": breakpoint.ignore_count,
                    "condition_error": breakpoint.condition_error,
                    "enabled": breakpoint.enabled,
                    "pcs": breakpoint.pcs.iter().copied().collect::<Vec<_>>(),
                })
            })
            .collect();
        assert_eq!(Value::Array(ours), expected["breakpoints"], "breakpoints {index}");
    }
}
