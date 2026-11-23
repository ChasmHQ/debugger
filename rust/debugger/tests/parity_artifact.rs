//! Differential check of the artifact model against the recorded Python reference:
//! CBOR metadata stripping, runtime comparison, and artifact lookup by code.

use std::collections::BTreeMap;

use chasm_debugger::artifact::{Artifact, Project, SourceFile, compare_runtime};
use chasm_debugger::code::CodeIndex;
use chasm_debugger::frames::FunctionIndex;
use chasm_debugger::mapping::LineIndex;
use chasm_debugger::metadata::strip_metadata;
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/mapping.json");
    let bytes = std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    serde_json::from_slice(&bytes).expect("parse mapping.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    assert!(text.len() % 2 == 0, "odd hex {text}");
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

fn immutables(value: &Value) -> BTreeMap<String, Vec<Value>> {
    value.as_object().map(|object| object.iter().map(|(key, refs)| (key.clone(), refs.as_array().cloned().unwrap_or_default())).collect()).unwrap_or_default()
}

fn artifact(deployed: &[u8], immutable_references: BTreeMap<String, Vec<Value>>) -> Artifact {
    Artifact {
        name: "Synthetic".to_string(),
        source_key: "Parity.sol".to_string(),
        abi: Vec::new(),
        bytecode: Vec::new(),
        deployed_bytecode: deployed.to_vec(),
        source_map: String::new(),
        deployed_source_map: String::new(),
        storage_layout: Value::Null,
        method_identifiers: BTreeMap::new(),
        immutable_references,
        source_range: (-1, -1),
    }
}

#[test]
fn function_index_matches_the_python_reference() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let build_info: Value = serde_json::from_slice(&std::fs::read(root.join("examples/web-debugger/build-info.json")).unwrap()).unwrap();
    let mut asts = BTreeMap::new();
    for (key, source) in build_info["output"]["sources"].as_object().unwrap() {
        if let Some(ast) = source.get("ast") {
            asts.insert(key.clone(), ast.clone());
        }
    }
    let index = FunctionIndex::new(&asts);
    let case = &reference()["frames"];

    let expected = case["functions"].as_array().unwrap();
    assert_eq!(index.functions().len(), expected.len(), "function count");
    for (ours, expected) in index.functions().iter().zip(expected) {
        assert_eq!(ours.name, expected["name"].as_str().unwrap());
        assert_eq!(ours.kind, expected["kind"].as_str().unwrap());
        assert_eq!(ours.contract, expected["contract"].as_str().unwrap());
        assert_eq!(ours.file_id, expected["file_id"].as_i64().unwrap());
        assert_eq!(ours.start, expected["start"].as_i64().unwrap());
        assert_eq!(ours.length, expected["length"].as_i64().unwrap());
        assert_eq!(ours.visibility, expected["visibility"].as_str().unwrap());
        assert_eq!(ours.state_mutability, expected["state_mutability"].as_str().unwrap());
        assert_eq!(ours.ast_id, expected["ast_id"].as_i64().unwrap());
        assert_eq!(&display(&ours.parameters), expected["parameters"].as_array().unwrap());
        assert_eq!(&display(&ours.returns), expected["returns"].as_array().unwrap());
        assert_eq!(ours.display_name(), expected["display_name"].as_str().unwrap());
        assert_eq!(ours.signature(), expected["signature"].as_str().unwrap());
        assert_eq!(ours.end(), expected["end"].as_i64().unwrap());
    }

    let contracts: Vec<Value> = case["contracts"].as_array().unwrap().to_vec();
    for row in contracts {
        let row = row.as_array().unwrap();
        let file_id = row[0].as_i64().unwrap();
        let start = row[1].as_i64().unwrap();
        let name = row[3].as_str().unwrap();
        assert_eq!(index.contract_at(file_id, start + 1), name);
    }

    for lookup in case["lookups"].as_array().unwrap() {
        let file_id = lookup["file_id"].as_i64().unwrap();
        let offset = lookup["offset"].as_i64().unwrap();
        let function = index.at_offset(file_id, offset).map(|function| function.display_name());
        assert_eq!(function, lookup["function"].as_str().map(str::to_string), "function at {offset}");
        assert_eq!(index.contract_at(file_id, offset), lookup["contract"].as_str().unwrap(), "contract at {offset}");
    }
    for (name, expected) in case["finds"].as_object().unwrap() {
        let found: Vec<String> = index.find(name).iter().map(|function| function.display_name()).collect();
        let expected: Vec<String> = expected.as_array().unwrap().iter().map(|value| value.as_str().unwrap().to_string()).collect();
        assert_eq!(found, expected, "find({name})");
    }
}

fn display(parameters: &[(String, String)]) -> Vec<Value> {
    parameters.iter().map(|(kind, name)| serde_json::json!([kind, name])).collect()
}

#[test]
fn code_index_line_lookups_match_the_python_reference() {
    let reference = reference();
    let case = &reference["code_index"];
    let code = hex_decode(case["code"].as_str().unwrap());
    let source_map = case["source_map"].as_str().unwrap().to_string();
    let text = case["text"].as_str().unwrap().to_string();
    let file_id = case["file_id"].as_i64().unwrap();

    let source = SourceFile { key: "Parity.sol".into(), abs_path: "/tmp/workspace/Parity.sol".into(), text: text.clone(), file_id };
    let mut contract = artifact(&code, BTreeMap::new());
    contract.name = "Synth".into();
    contract.deployed_source_map = source_map;
    let mut sources = BTreeMap::new();
    sources.insert("Parity.sol".to_string(), source);
    let mut artifacts = BTreeMap::new();
    artifacts.insert("Parity.sol:Synth".to_string(), contract);
    let project = Project::new(sources, artifacts, BTreeMap::new(), "0.8.28".to_string());

    let mut line_indexes = std::collections::HashMap::new();
    line_indexes.insert(0, LineIndex::new(&text));
    let index = CodeIndex::new(&project, line_indexes);

    for (name, expected) in case["file_lookups"].as_object().unwrap() {
        let expected = expected.as_i64();
        assert_eq!(index.file_id_for(name), expected, "file_id_for {name}");
    }
    for line in case["lines"].as_array().unwrap() {
        let number = line["line"].as_u64().unwrap() as usize;
        let (snapped, pcs) = index.resolve_line(file_id, number);
        assert_eq!(snapped, line["snapped"].as_u64().unwrap() as usize, "snapped line for {number}");
        let expected: Vec<usize> = line["pcs"].as_array().unwrap().iter().map(|pc| pc.as_u64().unwrap() as usize).collect();
        assert_eq!(pcs, expected, "pcs for line {number}");
    }
}

#[test]
fn metadata_stripping_matches_the_python_reference() {
    for case in reference()["metadata"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let code = hex_decode(case["code"].as_str().unwrap());
        let expected = hex_decode(case["stripped"].as_str().unwrap());
        assert_eq!(strip_metadata(&code), expected, "strip_metadata for {name}");
    }
}

#[test]
fn runtime_comparison_matches_the_python_reference() {
    for (index, case) in reference()["runtime"].as_array().unwrap().iter().enumerate() {
        let deployed = hex_decode(case["deployed"].as_str().unwrap());
        let reference_code = hex_decode(case["reference"].as_str().unwrap());
        let result = compare_runtime(&artifact(&deployed, immutables(&case["immutables"])), &reference_code);
        let ours = serde_json::to_value(&result).unwrap();
        assert_eq!(&ours, &case["result"], "compare_runtime case {index}");
    }
}

#[test]
fn artifact_lookup_matches_the_python_reference() {
    for case in reference()["lookups"].as_array().unwrap() {
        let mut artifacts = BTreeMap::new();
        for (qualified, spec) in case["artifacts"].as_object().unwrap() {
            let deployed = hex_decode(spec["deployed"].as_str().unwrap());
            let mut entry = artifact(&deployed, immutables(&spec["immutables"]));
            let (source_key, name) = qualified.split_once(':').unwrap();
            entry.source_key = source_key.to_string();
            entry.name = name.to_string();
            artifacts.insert(qualified.clone(), entry);
        }
        let project = Project::new(BTreeMap::new(), artifacts, BTreeMap::new(), "0.8.28".to_string());
        for query in case["queries"].as_array().unwrap() {
            let code = hex_decode(query["code"].as_str().unwrap());
            let found = project.artifact_for_code(&code).map(Artifact::qualified_name);
            let expected = query["found"].as_str().map(str::to_string);
            assert_eq!(found, expected, "lookup for {}", query["code"]);
        }
    }
}
