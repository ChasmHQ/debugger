//! Differential gate for `chasm-native run --console <test>.sol` against
//! `tests/parity/reference/run.json` (`tests/parity/gen_run_reference.py`): the same stdin
//! command script, then exit code, stdout and stderr byte for byte, line endings included.
//! The project's absolute path is the only value replaced (`<ROOT>`), as the generator does.

use std::io::Write;
use std::process::{Command, Stdio};

use serde_json::Value;

#[test]
fn run_console_prints_what_python_prints() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").canonicalize().unwrap();
    let project = root.join("tests").join("foundry_project");
    let project = project.to_string_lossy().trim_start_matches(r"\\?\").to_string();
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/run.json")).expect("run.json")).unwrap();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 9, "run corpus shrank");
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let args: Vec<&str> = case["args"].as_array().unwrap().iter().map(|arg| arg.as_str().unwrap()).collect();
        let mut child = Command::new(env!("CARGO_BIN_EXE_chasm-native"))
            .args(&args)
            .current_dir(&root)
            .env("COLUMNS", "100")
            .env_remove("CHASM_SOLC")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("run chasm-native");
        child.stdin.take().unwrap().write_all(case["stdin"].as_str().unwrap().as_bytes()).unwrap();
        let output = child.wait_with_output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout).replace(&project, "<ROOT>");
        let stderr = String::from_utf8_lossy(&output.stderr).replace(&project, "<ROOT>");
        assert_eq!(stdout, case["stdout"].as_str().unwrap(), "{name}: stdout");
        assert_eq!(stderr, case["stderr"].as_str().unwrap(), "{name}: stderr");
        assert_eq!(output.status.code(), case["code"].as_i64().map(|code| code as i32), "{name}: exit code");
    }
}
