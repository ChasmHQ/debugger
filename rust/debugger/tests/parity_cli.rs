//! Differential gate for the command line: exit codes, stdout and stderr for the
//! parser-level cases in `tests/parity/reference/cli.json`, produced by
//! `tests/parity/gen_cli_reference.py` from the real `python -m chasm_debugger`.

use chasm_debugger::cli::{ParsedLine, parse};
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/cli.json");
    serde_json::from_slice(&std::fs::read(path).expect("read cli.json")).expect("parse cli.json")
}

#[test]
fn cli_screens_and_errors_match_the_python_frontend() {
    let reference = reference();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 17, "cli corpus shrank");
    for case in cases {
        let args: Vec<String> = case["args"].as_array().unwrap().iter().map(|arg| arg.as_str().unwrap().to_string()).collect();
        let ours = match parse(&args) {
            Ok(ParsedLine::Help(text)) => (0, text, String::new()),
            Ok(ParsedLine::Run(_)) => panic!("case {args:?} parsed to a run; the corpus is parse-level only"),
            Err(error) => (error.exit, String::new(), error.stderr()),
        };
        let expected_code = case["code"].as_i64().unwrap() as i32;
        assert_eq!(ours.0, expected_code, "exit code for {args:?}");
        assert_eq!(ours.1, case["stdout"].as_str().unwrap(), "stdout for {args:?}");
        assert_eq!(ours.2, case["stderr"].as_str().unwrap(), "stderr for {args:?}");
    }
}
