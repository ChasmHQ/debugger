//! Differential gate for `chasm-native-mcp` against `tests/parity/reference/mcp.json`
//! (`tests/parity/gen_mcp_reference.py`): the same JSON-RPC messages, one at a time,
//! then every response line byte for byte (CRLF included) and the exit code.

use std::io::{BufRead, BufReader, Write};
use std::process::{Command, Stdio};

use serde_json::Value;

#[test]
fn mcp_answers_what_python_answers() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/mcp.json")).expect("mcp.json")).unwrap();
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() >= 3, "mcp corpus shrank");
    let mut failures = Vec::new();
    for case in cases {
        let name = case["name"].as_str().unwrap();
        // The reference ran with CHASM_NO_CACHE=1, which keeps the fixture clean.
        let mut child = Command::new(env!("CARGO_BIN_EXE_chasm-native-mcp"))
            .current_dir(&root)
            .env_remove("CHASM_SOLC")
            .env("CHASM_NO_CACHE", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("run chasm-native-mcp");
        let mut stdin = child.stdin.take().unwrap();
        let mut stdout = BufReader::new(child.stdout.take().unwrap());
        for exchange in case["exchanges"].as_array().unwrap() {
            let request = exchange["request"].as_str().unwrap();
            stdin.write_all(request.as_bytes()).unwrap();
            stdin.write_all(b"\n").unwrap();
            stdin.flush().unwrap();
            let Some(expected) = exchange["response"].as_str() else { continue };
            let mut line = String::new();
            stdout.read_line(&mut line).unwrap();
            if line != expected {
                let at = line.bytes().zip(expected.bytes()).position(|(left, right)| left != right).unwrap_or(line.len().min(expected.len()));
                let from = at.saturating_sub(100);
                failures.push(format!(
                    "{name}: {}\n  rust:   …{:?}\n  python: …{:?}",
                    &request[..request.len().min(140)],
                    line.get(from..(at + 160).min(line.len())).unwrap_or(&line),
                    expected.get(from..(at + 160).min(expected.len())).unwrap_or(expected),
                ));
            }
        }
        drop(stdin);
        let mut rest = String::new();
        stdout.read_line(&mut rest).unwrap();
        assert_eq!(rest, "", "{name}: output after EOF");
        let status = child.wait().unwrap();
        assert_eq!(status.code(), case["code"].as_i64().map(|code| code as i32), "{name}: exit code");
    }
    assert!(failures.is_empty(), "{} mismatches\n{}", failures.len(), failures.join("\n\n"));
}
