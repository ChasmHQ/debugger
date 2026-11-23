//! Differential check of the artifact model against the recorded Python reference:
//! CBOR metadata stripping, runtime comparison, and artifact lookup by code.

use std::collections::BTreeMap;

use chasm_debugger::artifact::{Artifact, Project, SourceFile, compare_runtime};
use chasm_debugger::code::CodeIndex;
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
