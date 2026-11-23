//! Differential check of the static locals index against the recorded Python reference.

use std::collections::{BTreeMap, HashMap};

use chasm_debugger::artifact::Artifact;
use chasm_debugger::locals::index::{LocalsIndex, declaration_pcs};
use chasm_debugger::locals::layout::stack_slots;
use chasm_debugger::mapping::{LineIndex, PcMap};
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/modules.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse modules.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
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

fn var_json(var: &chasm_debugger::locals::index::LocalVar, index: &LocalsIndex) -> Value {
    serde_json::json!({
        "ast_id": var.ast_id,
        "name": var.name,
        "type_string": var.type_string,
        "location": var.location,
        "kind": var.kind,
        "file_id": var.file_id,
        "start": var.start,
        "length": var.length,
        "scope_start": var.scope_start,
        "scope_end": var.scope_end,
        "statement_start": var.statement_start,
        "statement_end": var.statement_end,
        "function_id": var.function_id,
        "index": var.index,
        "end": var.end(),
        "slots": var.slots(),
        "display_type": var.display_type(),
        "modifier_owned": index.owned_by_modifier(var),
    })
}

#[test]
fn locals_index_matches_the_python_reference() {
    let (asts, artifact, line_indexes) = workshop();
    let index = LocalsIndex::new(&asts);
    let case = &reference()["locals"];

    for expected in case["functions"].as_array().unwrap() {
        let function_id = expected["function_id"].as_i64().unwrap();
        let entry = index.for_function(function_id).unwrap_or_else(|| panic!("function {function_id}"));
        for (ours, expected) in entry.params.iter().zip(expected["params"].as_array().unwrap()) {
            assert_eq!(&var_json(ours, &index), expected, "param");
        }
        assert_eq!(entry.params.len(), expected["params"].as_array().unwrap().len());
        for (ours, expected) in entry.returns.iter().zip(expected["returns"].as_array().unwrap()) {
            assert_eq!(&var_json(ours, &index), expected, "return");
        }
        assert_eq!(entry.returns.len(), expected["returns"].as_array().unwrap().len());
        for (ours, expected) in entry.body.iter().zip(expected["body"].as_array().unwrap()) {
            assert_eq!(&var_json(ours, &index), expected, "local");
        }
        assert_eq!(entry.body.len(), expected["body"].as_array().unwrap().len());
    }

    for expected in case["by_range"].as_array().unwrap() {
        let file_id = expected["file_id"].as_i64().unwrap();
        let start = expected["start"].as_i64().unwrap();
        let length = expected["length"].as_i64().unwrap();
        let found = index.at_range(file_id, start, length).map(|var| var.ast_id);
        assert_eq!(found, expected["ast_id"].as_i64(), "at_range {file_id}:{start}:{length}");
    }

    for expected in case["by_ast_id"].as_array().unwrap() {
        let ast_id = expected["ast_id"].as_i64().unwrap();
        assert_eq!(index.by_ast_id(ast_id).map(|var| var.name.as_str()), expected["name"].as_str(), "by_ast_id {ast_id}");
    }

    for expected in case["visible"].as_array().unwrap() {
        let function_id = expected["function_id"].as_i64().unwrap();
        let offset = expected["offset"].as_i64().unwrap();
        let ours: Vec<i64> = index.visible(function_id, offset).iter().map(|var| var.ast_id).collect();
        let wanted: Vec<i64> = expected["vars"].as_array().unwrap().iter().map(|var| var.as_i64().unwrap()).collect();
        assert_eq!(ours, wanted, "visible({function_id}, {offset})");
    }

    let pc_map = PcMap::new(&artifact.deployed_bytecode, &artifact.deployed_source_map, &line_indexes);
    let declarations = declaration_pcs(&pc_map, &index);
    let ours: Vec<Value> = declarations.iter().map(|(pc, var)| serde_json::json!({"pc": pc, "ast_id": var.ast_id})).collect();
    assert_eq!(Value::Array(ours), case["declarations"], "declaration pcs");

    for (key, expected) in case["referenced"].as_object().unwrap() {
        let ours: Vec<String> = chasm_debugger::locals::index::referenced_names(key).into_iter().collect();
        let wanted: Vec<String> = expected.as_array().unwrap().iter().map(|name| name.as_str().unwrap().to_string()).collect();
        assert_eq!(ours, wanted, "referenced_names({key:?})");
    }

    for (key, expected) in case["slots"].as_object().unwrap() {
        let (type_string, location) = key.rsplit_once('|').unwrap();
        assert_eq!(stack_slots(type_string, location), expected.as_u64().map(|value| value as usize), "stack_slots({key:?})");
    }
}

#[test]
fn shadowed_names_resolve_like_python() {
    let reference = reference();
    let case = &reference["shadow"];
    let asts: BTreeMap<String, Value> = case["ast"].as_object().unwrap().iter().map(|(key, value)| (key.clone(), value.clone())).collect();
    let index = LocalsIndex::new(&asts);
    for expected in case["visible"].as_array().unwrap() {
        let offset = expected["offset"].as_i64().unwrap();
        let ours: Vec<i64> = index.visible(102, offset).iter().map(|var| var.ast_id).collect();
        let wanted: Vec<i64> = expected["vars"].as_array().unwrap().iter().map(|id| id.as_i64().unwrap()).collect();
        assert_eq!(ours, wanted, "visible at {offset}");
    }
}
