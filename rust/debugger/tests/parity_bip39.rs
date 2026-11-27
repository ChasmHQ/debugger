//! Differential gate for multi-language BIP-39 derivation against
//! `tests/parity/reference/bip39.json` (`tests/parity/gen_bip39_reference.py`): every
//! wordlist eth-account ships, the NFC/NFKD boundary, and the detection refusals.

use chasm_debugger::cheatcodes::{CheatState, MemoryHost, apply_cheat, bip39};
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/bip39.json");
    serde_json::from_slice(&std::fs::read(path).expect("read bip39.json")).expect("parse bip39.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

fn caller() -> revm::primitives::Address {
    revm::primitives::Address::from_slice(&hex_decode("2000000000000000000000000000000000000002"))
}

#[test]
fn every_bip39_language_derives_what_python_derives() {
    let reference = reference();
    let languages = reference["languages"].as_array().unwrap();
    assert_eq!(languages.len(), 9, "every eth-account wordlist");
    for entry in languages {
        let language = entry["language"].as_str().unwrap();
        assert_eq!(bip39::wordlist(language).len() as u64, entry["wordlist_size"].as_u64().unwrap(), "{language} wordlist size");
        for case in entry["cases"].as_array().unwrap() {
            check_case(case, language);
        }
    }
    for case in reference["expansion"].as_array().unwrap() {
        // Python detects the language on the raw words before expanding, so a phrase of
        // prefixes is refused; the port must refuse it the same way.
        check_case(case, "expansion");
    }
    for case in reference["detection"].as_array().unwrap() {
        check_case(case, "detection");
    }
}

fn check_case(case: &Value, label: &str) {
    let mut cheats = CheatState::new();
    let mut host = MemoryHost::new();
    let calldata = hex_decode(case["calldata"].as_str().unwrap());
    let ours = match apply_cheat(&mut cheats, &mut host, &calldata, Some(caller())) {
        Ok(output) => Ok(format!("0x{}", chasm_debugger::artifact::hex_lower(&output))),
        Err(error) => Err(error.to_string()),
    };
    let ours_json = match &ours {
        Ok(output) => serde_json::json!({"output": output}),
        Err(error) => serde_json::json!({"error": error}),
    };
    let expected = match case.get("output").and_then(Value::as_str) {
        Some(output) => serde_json::json!({"output": format!("0x{output}")}),
        None => serde_json::json!({"error": case["error"]}),
    };
    assert_eq!(ours_json, expected, "{label}: {}", case["calldata"]);
}
