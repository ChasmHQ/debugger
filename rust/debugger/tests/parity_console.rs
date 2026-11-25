//! Differential gate for console.log decoding against `tests/parity/reference/console.json`.

use chasm_debugger::console_log::{decode_console_log, table_len};
use serde_json::Value;

mod common;
use common::hex_decode;

#[test]
fn console_lines_match_the_python_decoder() {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/console.json");
    let reference: Value = serde_json::from_slice(&std::fs::read(path).expect("read console.json")).expect("parse console.json");
    assert_eq!(table_len() as u64, reference["table_size"].as_u64().unwrap(), "table size");
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() > 350, "console corpus shrank");
    for case in cases {
        let data = case["data"].as_str().unwrap();
        let ours = decode_console_log(&hex_decode(data));
        assert_eq!(ours.as_deref(), case["line"].as_str(), "payload {data}");
    }
}
