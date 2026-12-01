//! Differential gate for the strict ABI decoder against `eth_abi.decode`
//! (`tests/parity/reference/abi.json`, `tests/parity/gen_abi_reference.py`).

use chasm_debugger::abi_decode::decode_values;
use serde_json::Value;

#[test]
fn abi_decoding_matches_eth_abi() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/abi.json")).expect("abi.json")).unwrap();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 140, "abi corpus shrank");
    let mut failures = Vec::new();
    for case in cases {
        let types: Vec<String> = case["types"].as_array().unwrap().iter().map(|kind| kind.as_str().unwrap().to_string()).collect();
        let data = chasm_debugger::artifact::hex_decode(case["data"].as_str().unwrap()).unwrap();
        let ours = decode_values(&types, &data);
        match (ours, case["ok"].as_bool().unwrap()) {
            (None, false) => {}
            (Some(values), true) => {
                let reprs: Vec<String> = values.iter().map(|value| value.repr()).collect();
                let shown: Vec<String> = values.iter().map(|value| value.shown()).collect();
                let expected_repr: Vec<String> = case["repr"].as_array().unwrap().iter().map(|item| item.as_str().unwrap().to_string()).collect();
                let expected_str: Vec<String> = case["str"].as_array().unwrap().iter().map(|item| item.as_str().unwrap().to_string()).collect();
                if reprs != expected_repr || shown != expected_str {
                    failures.push(format!("{types:?} {}: ours {reprs:?} python {expected_repr:?}", case["data"]));
                }
            }
            (ours, _) => failures.push(format!("{types:?} {}: ours {:?}, python ok={} {}", case["data"], ours.map(|values| values.len()), case["ok"], case["error"])),
        }
    }
    assert!(failures.is_empty(), "{} mismatches:\n{}", failures.len(), failures.join("\n"));
}
