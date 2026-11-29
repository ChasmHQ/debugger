//! Differential gate for `chasm-native doctor` against `tests/parity/reference/doctor.json`
//! (`tests/parity/gen_doctor_reference.py`): the same environments, the same report lines
//! and exit codes. The `python` line is normalised on both sides; nothing else is.

use std::process::Command;

use serde_json::Value;

/// The same normalisation as the generator, line endings kept.
fn normalise(text: &str) -> String {
    text.split('\n')
        .map(|line| {
            if line.get(2..).is_some_and(|rest| rest.starts_with("python ")) {
                let ending = if line.ends_with('\r') { "\r" } else { "" };
                format!("{}python     <interpreter>{ending}", &line[..2])
            } else {
                line.to_string()
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn doctor_reports_what_python_reports() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/doctor.json")).expect("doctor.json")).unwrap();
    for (name, case) in reference.as_object().unwrap() {
        let mut command = Command::new(env!("CARGO_BIN_EXE_chasm-native"));
        command.arg("doctor").current_dir(&root);
        for variable in ["CHASM_SOLC", "CHASM_NODE", "SOLCX_BINARY_PATH", "CHASM_NO_CACHE"] {
            command.env_remove(variable);
        }
        for (key, value) in case["env"].as_object().unwrap() {
            command.env(key, value.as_str().unwrap());
        }
        let output = command.output().expect("run chasm-native");
        let stdout = normalise(&String::from_utf8_lossy(&output.stdout));
        assert_eq!(output.status.code(), case["code"].as_i64().map(|code| code as i32), "{name}: exit code");
        assert_eq!(stdout, case["stdout"].as_str().unwrap(), "{name}: stdout");
        assert_eq!(String::from_utf8_lossy(&output.stderr), case["stderr"].as_str().unwrap(), "{name}: stderr");
    }
}
