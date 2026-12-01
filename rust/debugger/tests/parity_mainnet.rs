//! Differential gate for `chasm-native replay` / `fork` against
//! `tests/parity/reference/mainnet.json` (`tests/parity/gen_mainnet_reference.py`).
//!
//! Online cases talk to the same synthetic RPC the generator used
//! (`tests/parity/fork_fixture.py`), started here on 127.0.0.1 port 0, so a busy port is
//! never an issue: the OS hands out a free one and the URL reaches the binary only
//! through `CHASM_TEST_RPC`. Every stdout/stderr byte and exit code is compared, and a
//! `--capture` case compares the file it wrote.

use std::io::{BufRead, BufReader, Write};
use std::process::{Child, Command, Stdio};

use serde_json::Value;

struct Fixture {
    child: Child,
    url: String,
}

impl Fixture {
    fn start(root: &std::path::Path) -> Self {
        let python = root.join(".venv/Scripts/python.exe");
        let python = if python.exists() { python } else { root.join(".venv/bin/python") };
        let mut child = Command::new(python)
            .arg("tests/parity/fork_fixture.py")
            .current_dir(root)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()
            .expect("start the synthetic RPC");
        let mut line = String::new();
        BufReader::new(child.stdout.as_mut().unwrap()).read_line(&mut line).unwrap();
        let url = line.trim().to_string();
        assert!(url.starts_with("http://127.0.0.1:"), "fixture printed {url:?}");
        Self { child, url }
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(self.child.stdin.take());
        let _ = self.child.wait();
    }
}

#[test]
fn replay_and_fork_print_what_python_prints() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/mainnet.json")).expect("mainnet.json")).unwrap();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 19, "mainnet corpus shrank");
    let fixture = Fixture::start(&root);
    let scratch = root.join("target/mainnet-gate");
    let mut failures = Vec::new();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        let _ = std::fs::remove_dir_all(&scratch);
        std::fs::create_dir_all(&scratch).unwrap();
        if let Some(existing) = case["existing"].as_str() {
            std::fs::write(scratch.join(existing), "{}").unwrap();
        }
        let args: Vec<String> = case["args"].as_array().unwrap().iter().map(|arg| arg.as_str().unwrap().replace("{tmp}", "target/mainnet-gate")).collect();
        let mut command = Command::new(env!("CARGO_BIN_EXE_chasm-native"));
        command.args(&args).current_dir(&root).env("COLUMNS", "100").env_remove("CHASM_TEST_UNSET");
        if case["rpc"].as_bool() == Some(true) {
            command.env("CHASM_TEST_RPC", &fixture.url);
        } else {
            command.env_remove("CHASM_TEST_RPC");
        }
        let mut child = command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
        child.stdin.take().unwrap().write_all(case["stdin"].as_str().unwrap().as_bytes()).unwrap();
        let output = child.wait_with_output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout).replace(&fixture.url, "<URL>");
        let stderr = String::from_utf8_lossy(&output.stderr);
        let expected = case["stdout"].as_str().unwrap();
        if stdout != expected {
            let at = stdout.bytes().zip(expected.bytes()).position(|(left, right)| left != right).unwrap_or(stdout.len().min(expected.len()));
            let from = at.saturating_sub(160);
            failures.push(format!(
                "{name}: stdout differs at byte {at}\n  rust:   {:?}\n  python: {:?}",
                stdout.get(from..(at + 200).min(stdout.len())).unwrap_or(&stdout),
                expected.get(from..(at + 200).min(expected.len())).unwrap_or(expected)
            ));
        }
        if stderr != case["stderr"].as_str().unwrap() {
            failures.push(format!("{name}: stderr {stderr:?}"));
        }
        if output.status.code() != case["code"].as_i64().map(|code| code as i32) {
            failures.push(format!("{name}: exit {:?}, python {}", output.status.code(), case["code"]));
        }
        if let Some(capture) = case["capture"].as_str() {
            let written = std::fs::read_to_string(scratch.join(capture)).unwrap_or_default();
            if written != case["capture_bytes"].as_str().unwrap() {
                failures.push(format!("{name}: capture file differs"));
            }
        }
    }
    let _ = std::fs::remove_dir_all(&scratch);
    assert!(failures.is_empty(), "{}", failures.join("\n\n"));
}
