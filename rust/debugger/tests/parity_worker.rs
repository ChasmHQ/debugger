//! Differential gate for `chasm-native-worker` against `tests/parity/reference/worker.json`
//! (`tests/parity/gen_worker_reference.py`): the same request lines, then every stdout
//! byte and the exit code. Foundry mode on tests/foundry_project; no network.

use std::io::Write;
use std::process::{Command, Stdio};

use serde_json::Value;

/// The one host value a worker reports: Python's package version and engine are the
/// native build's own, recorded separately so a version bump does not hide a diff.
fn host_neutral(text: &str) -> String {
    text.to_string()
}

#[test]
fn worker_answers_what_python_answers() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/worker.json")).expect("worker.json")).unwrap();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 7, "worker corpus shrank");
    let mut failures = Vec::new();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let mut child = Command::new(env!("CARGO_BIN_EXE_chasm-native-worker"))
            .current_dir(&root)
            .env_remove("CHASM_SOLC")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("run chasm-native-worker");
        child.stdin.take().unwrap().write_all(case["stdin"].as_str().unwrap().as_bytes()).unwrap();
        let output = child.wait_with_output().unwrap();
        assert_eq!(output.status.code(), case["code"].as_i64().map(|code| code as i32), "{name}: exit code");
        let actual = host_neutral(&String::from_utf8_lossy(&output.stdout));
        let expected = case["stdout"].as_str().unwrap();
        let requests: Vec<&str> = case["stdin"].as_str().unwrap().lines().collect();
        let (actual_lines, expected_lines): (Vec<&str>, Vec<&str>) = (actual.lines().collect(), expected.lines().collect());
        for (index, expected_line) in expected_lines.iter().enumerate() {
            let actual_line = actual_lines.get(index).copied().unwrap_or("<missing>");
            if actual_line != *expected_line {
                let at = actual_line.bytes().zip(expected_line.bytes()).position(|(left, right)| left != right).unwrap_or(actual_line.len().min(expected_line.len()));
                let from = at.saturating_sub(120);
                failures.push(format!(
                    "{name}: response {} to {}\n  rust:   …{}\n  python: …{}",
                    index + 1,
                    requests.get(index).unwrap_or(&"?"),
                    actual_line.get(from..(at + 200).min(actual_line.len())).unwrap_or(actual_line),
                    expected_line.get(from..(at + 200).min(expected_line.len())).unwrap_or(expected_line),
                ));
                break;
            }
        }
        if failures.is_empty() || !failures.last().unwrap().starts_with(name) {
            if actual_lines.len() != expected_lines.len() {
                failures.push(format!("{name}: {} responses, python {}", actual_lines.len(), expected_lines.len()));
            }
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n\n"));
}
