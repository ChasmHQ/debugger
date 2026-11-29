//! Differential gate for `chasm-native compile` against
//! `tests/parity/reference/compile.json` (`tests/parity/gen_compile_reference.py`): exit
//! code, stdout and stderr byte for byte, line endings included.

use std::process::Command;

use serde_json::Value;

#[test]
fn compile_prints_what_python_prints() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/compile.json")).expect("compile.json")).unwrap();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 8, "compile corpus shrank");
    for case in cases {
        let args: Vec<&str> = case["args"].as_array().unwrap().iter().map(|arg| arg.as_str().unwrap()).collect();
        let output = Command::new(env!("CARGO_BIN_EXE_chasm-native")).args(&args).current_dir(&root).env("COLUMNS", "100").env_remove("CHASM_SOLC").output().expect("run chasm-native");
        assert_eq!(output.status.code(), case["code"].as_i64().map(|code| code as i32), "{args:?}: exit code");
        assert_eq!(String::from_utf8_lossy(&output.stdout), case["stdout"].as_str().unwrap(), "{args:?}: stdout");
        assert_eq!(String::from_utf8_lossy(&output.stderr), case["stderr"].as_str().unwrap(), "{args:?}: stderr");
    }
}
