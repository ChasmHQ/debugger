//! Differential gate for the build cache and the forge-shaped artifacts against
//! `tests/parity/reference/cache.json` (`tests/parity/gen_cache_reference.py`).
//!
//! The same steps run on a fresh copy of tests/foundry_project under
//! target/cache-gate/rust: output bytes, every artifact byte, every cache unit's JSON and
//! `index.json` (timestamps replaced by their rank) must match after each step.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::Command;

use serde_json::{Map, Value, json};

fn copy_tree(from: &Path, to: &Path) {
    std::fs::create_dir_all(to).unwrap();
    for entry in std::fs::read_dir(from).unwrap() {
        let entry = entry.unwrap();
        let target = to.join(entry.file_name());
        if entry.file_type().unwrap().is_dir() {
            copy_tree(&entry.path(), &target);
        } else {
            std::fs::copy(entry.path(), target).unwrap();
        }
    }
}

fn files_under(base: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(base) else { return };
    for entry in entries {
        let path = entry.unwrap().path();
        if path.is_dir() {
            files_under(&path, out);
        } else {
            out.push(path);
        }
    }
}

/// Every `"created": <float>` replaced by `T<rank>` among the index's timestamps.
fn rank_timestamps(text: &str) -> String {
    let marker = "\"created\": ";
    let mut stamps: Vec<f64> = Vec::new();
    let mut pieces: Vec<(usize, usize, f64)> = Vec::new();
    let mut from = 0;
    while let Some(at) = text[from..].find(marker) {
        let start = from + at + marker.len();
        let end = start + text[start..].find(|character: char| !(character.is_ascii_digit() || "+-.e".contains(character))).unwrap_or(text.len() - start);
        let value: f64 = text[start..end].parse().unwrap();
        stamps.push(value);
        pieces.push((start, end, value));
        from = end;
    }
    stamps.sort_by(|left, right| left.partial_cmp(right).unwrap());
    let mut out = String::new();
    let mut last = 0;
    for (start, end, value) in pieces {
        out.push_str(&text[last..start]);
        out.push_str(&format!("T{}", stamps.iter().position(|stamp| *stamp == value).unwrap()));
        last = end;
    }
    out.push_str(&text[last..]);
    out
}

fn snapshot(project: &Path) -> Value {
    let mut paths = Vec::new();
    for base in ["cache", "out"] {
        files_under(&project.join(base), &mut paths);
    }
    let mut files = Map::new();
    for path in paths {
        let key = path.strip_prefix(project).unwrap().to_string_lossy().replace('\\', "/");
        let raw = std::fs::read(&path).unwrap();
        let entry = if key.ends_with(".json.gz") {
            let mut text = Vec::new();
            match flate2::read::GzDecoder::new(raw.as_slice()).read_to_end(&mut text).ok().and_then(|_| serde_json::from_slice::<Value>(&text).ok()) {
                Some(unit) => json!({"unit": unit}),
                None => json!({"corrupt": raw.iter().map(|byte| format!("{byte:02x}")).collect::<String>()}),
            }
        } else if key.ends_with("index.json") {
            json!({"index": rank_timestamps(&String::from_utf8(raw).unwrap())})
        } else {
            json!({"text": String::from_utf8(raw).unwrap()})
        };
        files.insert(key, entry);
    }
    Value::Object(files)
}

fn corrupt_newest(project: &Path) {
    let index: Value = serde_json::from_slice(&std::fs::read(project.join("cache/chasm/index.json")).unwrap()).unwrap();
    let units = index["units"].as_object().unwrap();
    let newest = units.iter().max_by(|left, right| left.1["created"].as_f64().partial_cmp(&right.1["created"].as_f64()).unwrap()).unwrap().0;
    std::fs::write(project.join(format!("cache/chasm/{newest}.json.gz")), b"not gzip").unwrap();
}

#[test]
fn cache_and_artifacts_match_python() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let reference: Value = serde_json::from_slice(&std::fs::read(root.join("tests/parity/reference/cache.json")).expect("cache.json")).unwrap();
    let steps = reference["steps"].as_array().unwrap();
    assert!(steps.len() >= 13, "cache corpus shrank");
    let relative = "target/cache-gate/rust";
    let project = root.join(relative);
    let _ = std::fs::remove_dir_all(&project);
    copy_tree(&root.join("tests/foundry_project"), &project);
    for step in steps {
        let label = step["label"].as_str().unwrap();
        if let Some(action) = step["action"].as_array() {
            match action[0].as_str().unwrap() {
                "append" => {
                    let path = project.join(action[1].as_str().unwrap());
                    let mut text = std::fs::read(&path).unwrap();
                    text.extend_from_slice(action[2].as_str().unwrap().as_bytes());
                    std::fs::write(path, text).unwrap();
                }
                "append2" => {
                    for name in [&action[1], &action[2]] {
                        let path = project.join(name.as_str().unwrap());
                        let mut text = std::fs::read(&path).unwrap();
                        text.extend_from_slice(b"\n// both\n");
                        std::fs::write(path, text).unwrap();
                    }
                }
                "write" => {
                    let path = project.join(action[1].as_str().unwrap());
                    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
                    std::fs::write(path, action[2].as_str().unwrap()).unwrap();
                }
                "rmtree" => std::fs::remove_dir_all(project.join(action[1].as_str().unwrap())).unwrap(),
                "corrupt" => corrupt_newest(&project),
                other => panic!("unknown action {other}"),
            }
        }
        let mut command = Command::new(env!("CARGO_BIN_EXE_chasm-native"));
        command.arg("compile").arg("--no-install");
        for arg in step["args"].as_array().unwrap() {
            command.arg(arg.as_str().unwrap());
        }
        command.arg(relative).current_dir(&root).env("COLUMNS", "100").env_remove("CHASM_SOLC").env_remove("CHASM_NO_CACHE");
        for (key, value) in step["env"].as_object().unwrap() {
            command.env(key, value.as_str().unwrap());
        }
        let output = command.output().expect("run chasm-native");
        let stdout = String::from_utf8_lossy(&output.stdout).replace(relative, "<project>").replace(&relative.replace('/', "\\"), "<project>");
        assert_eq!(output.status.code(), step["code"].as_i64().map(|code| code as i32), "{label}: exit code");
        assert_eq!(stdout, step["stdout"].as_str().unwrap(), "{label}: stdout");
        assert_eq!(String::from_utf8_lossy(&output.stderr), step["stderr"].as_str().unwrap(), "{label}: stderr");
        let files = snapshot(&project);
        let expected = step["files"].as_object().unwrap();
        let ours = files.as_object().unwrap();
        assert_eq!(ours.keys().collect::<Vec<_>>(), expected.keys().collect::<Vec<_>>(), "{label}: file set");
        for (key, value) in expected {
            assert!(ours[key] == *value, "{label}: {key} differs");
        }
    }
}
