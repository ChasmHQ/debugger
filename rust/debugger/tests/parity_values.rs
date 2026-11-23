//! Differential check of the locals value decoder and frame reconstruction against the
//! recorded Python reference.
//!
//! `tests/parity/reference/values.json` is produced by
//! `tests/parity/gen_values_reference.py` from the Python frontend, so this test needs
//! no Python at test time.

use std::collections::{BTreeMap, HashMap};

use chasm_debugger::artifact::Artifact;
use chasm_debugger::frames::{FunctionIndex, FunctionInfo};
use chasm_debugger::locals::index::{LocalVar, LocalsIndex};
use chasm_debugger::locals::values::{LocalValue, MemoryReader, decode_value_type, read_local};
use chasm_debugger::mapping::{LineIndex, PcMap};
use chasm_debugger::session::framelocals::{Frame, InternalFrame, SlotPositions, read_frame_locals};
use revm::primitives::U256;
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/values.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse values.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    assert!(text.len() % 2 == 0, "odd hex {text}");
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

fn parse_word(text: &str) -> U256 {
    let digits = text.strip_prefix("0x").unwrap_or(text);
    if digits.is_empty() {
        return U256::ZERO;
    }
    U256::from_str_radix(digits, 16).unwrap_or_else(|error| panic!("word {text}: {error:?}"))
}

fn word_hex(word: &U256) -> String {
    format!("0x{word:x}")
}

fn parse_words(value: &Value) -> Vec<U256> {
    value.as_array().unwrap().iter().map(|word| parse_word(word.as_str().unwrap())).collect()
}

fn parse_segments(value: &Value) -> Vec<(usize, Vec<u8>)> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|segment| (segment["offset"].as_u64().unwrap() as usize, hex_decode(segment["hex"].as_str().unwrap())))
        .collect()
}

/// A memory reader over sparse segments; gaps and reads past the end read as zero.
fn memory_reader(segments: Vec<(usize, Vec<u8>)>) -> impl Fn(usize, usize) -> Vec<u8> {
    move |start, size| {
        let mut data = vec![0u8; size];
        for (offset, chunk) in &segments {
            let low = start.max(*offset);
            let high = start.saturating_add(size).min(offset.saturating_add(chunk.len()));
            if low < high {
                data[low - start..high - start].copy_from_slice(&chunk[low - offset..high - offset]);
            }
        }
        data
    }
}

fn local_json(value: &LocalValue) -> Value {
    serde_json::json!({
        "name": value.name,
        "type_label": value.type_label,
        "display": value.display,
        "available": value.available,
        "reason": value.reason,
        "kind": value.kind,
        "abi_type": value.abi_type,
        "abi_value": match &value.abi_value {
            Some(abi_value) => abi_value.clone(),
            None => Value::Null,
        },
        "words": value.words.iter().map(word_hex).collect::<Vec<_>>(),
        "position": value.position,
        "writable": value.writable,
        "bindable": value.bindable(),
    })
}

fn synthetic_var(value: &Value) -> LocalVar {
    LocalVar {
        ast_id: -1,
        name: value["name"].as_str().unwrap().to_string(),
        type_string: value["type_string"].as_str().unwrap().to_string(),
        location: value["location"].as_str().unwrap().to_string(),
        kind: value["kind"].as_str().unwrap().to_string(),
        file_id: 0,
        start: 0,
        length: 0,
        scope_start: 0,
        scope_end: 0,
        statement_start: -1,
        statement_end: -1,
        function_id: -1,
        index: 0,
    }
}

fn build_internals(value: &Value, functions: &[FunctionInfo]) -> Vec<InternalFrame> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|entry| {
            let function = entry["function_ast_id"].as_i64().map(|ast_id| {
                functions
                    .iter()
                    .find(|function| function.ast_id == ast_id)
                    .unwrap_or_else(|| panic!("function {ast_id} missing from the AST index"))
                    .clone()
            });
            let mut slots = SlotPositions::new();
            for slot in entry["slots"].as_array().unwrap() {
                slots.insert(slot[0].as_i64().unwrap(), slot[1].as_i64().unwrap());
            }
            InternalFrame {
                function,
                entry_pc: entry["entry_pc"].as_u64().unwrap() as usize,
                call_site_pc: entry["call_site_pc"].as_i64().unwrap(),
                return_pc: entry["return_pc"].as_u64().map(|pc| pc as usize),
                entry_sp: entry["entry_sp"].as_i64(),
                slots,
            }
        })
        .collect()
}

fn build_declarations(value: &Value, index: &LocalsIndex) -> BTreeMap<usize, LocalVar> {
    let mut declarations = BTreeMap::new();
    for pair in value.as_array().unwrap() {
        let pc = pair[0].as_u64().unwrap() as usize;
        let ast_id = pair[1].as_i64().unwrap();
        let var = index.by_ast_id(ast_id).unwrap_or_else(|| panic!("declaration {ast_id} missing from the locals index"));
        declarations.insert(pc, var.clone());
    }
    declarations
}

/// The ASTs, artifact and line indexes the generator saw for WorkshopVault.
fn workshop() -> (BTreeMap<String, Value>, Artifact, HashMap<i64, LineIndex>) {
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
    let deployed = contract["evm"]["deployedBytecode"]["object"].as_str().unwrap();
    let artifact = Artifact {
        name: "WorkshopVault".to_string(),
        source_key: "WorkshopVault.sol".to_string(),
        abi: Vec::new(),
        bytecode: Vec::new(),
        deployed_bytecode: hex_decode(deployed),
        source_map: String::new(),
        deployed_source_map: contract["evm"]["deployedBytecode"]["sourceMap"].as_str().unwrap().to_string(),
        storage_layout: Value::Null,
        method_identifiers: BTreeMap::new(),
        immutable_references: BTreeMap::new(),
        source_range: (-1, -1),
    };
    (asts, artifact, line_indexes)
}

#[test]
fn decode_value_type_matches_the_python_reference() {
    let reference = reference();
    let cases = reference["decode_value_type"].as_array().expect("decode cases");
    assert!(!cases.is_empty(), "no decode cases recorded");
    for case in cases {
        let type_string = case["type_string"].as_str().unwrap();
        let word = parse_word(case["word"].as_str().unwrap());
        let (display, abi_type, abi_value) = decode_value_type(word, type_string);
        assert_eq!(display, case["expected"]["display"].as_str().unwrap(), "display for {type_string:?}");
        assert_eq!(abi_type, case["expected"]["abi_type"].as_str().unwrap(), "abi type for {type_string:?}");
        assert_eq!(abi_value, case["expected"]["abi_value"], "abi value for {type_string:?}");
    }
}

#[test]
fn read_local_matches_the_python_reference() {
    let reference = reference();
    let cases = reference["read_local"].as_array().expect("local cases");
    assert!(!cases.is_empty(), "no local cases recorded");
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let var = synthetic_var(&case["var"]);
        let words = parse_words(&case["words"]);
        let read = memory_reader(parse_segments(&case["memory"]));
        let reader: MemoryReader<'_> = &read;
        let value = read_local(&var, &words, reader);
        assert_eq!(local_json(&value), case["expected"], "local case {name:?}");
    }
}

#[test]
fn frame_locals_match_the_python_reference() {
    let (asts, artifact, line_indexes) = workshop();
    let index = LocalsIndex::new(&asts);
    let pc_map = PcMap::new(&artifact.deployed_bytecode, &artifact.deployed_source_map, &line_indexes);
    let function_index = FunctionIndex::new(&asts);
    let reference = reference();
    let cases = reference["frame_locals"].as_array().expect("frame cases");
    assert!(!cases.is_empty(), "no frame cases recorded");
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let internals = build_internals(&case["internals"], function_index.functions());
        let declarations = build_declarations(&case["decl_pcs"], &index);
        let stack = parse_words(&case["stack"]);
        let read = memory_reader(parse_segments(&case["memory"]));
        let reader: MemoryReader<'_> = &read;
        let frame = Frame::new(&internals, &declarations, Some(&pc_map));
        let internal_index = case["internal_index"].as_u64().map(|index| index as usize);
        let unavailable_reason = case["unavailable_reason"].as_str();
        let rows = read_frame_locals(
            &index,
            &frame,
            &stack,
            case["program_counter"].as_u64().unwrap() as usize,
            reader,
            internal_index,
            unavailable_reason,
        );
        let ours: Vec<Value> = rows.iter().map(local_json).collect();
        assert_eq!(&Value::Array(ours), &case["expected"], "frame case {name:?}");
    }
}
