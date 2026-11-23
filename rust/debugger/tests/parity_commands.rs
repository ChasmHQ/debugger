//! Differential check of the command layer against the recorded Python reference.
//!
//! `tests/parity/reference/commands.json` is produced by
//! `tests/parity/gen_commands_reference.py`, so this test needs no Python at test
//! time. It covers the parsing helpers (including the difflib port), result defaults,
//! rendering escapes, the verb table ordering that `did_you_mean` consumes, and the
//! `help` text byte-for-byte.
//!
//! `@file` fixtures are written at test time from the reference's `files` maps. The
//! recorded arguments carry `{root}`, `{root_fwd}` and `{root_noslash}` tokens so the
//! Python run and this run can use different temporary directories.

use chasm_debugger::commands::help;
use chasm_debugger::commands::parsing::{
    self, ConvenienceKind, ConvenienceMatch,
};
use chasm_debugger::commands::render;
use chasm_debugger::commands::result::CommandResult;
use revm::primitives::U256;
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/parity/reference/commands.json");
    let bytes = std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    serde_json::from_slice(&bytes).expect("parse commands.json")
}

fn as_text(value: &Value) -> &str {
    value.as_str().unwrap()
}

fn as_texts(value: &Value) -> Vec<&str> {
    value.as_array().unwrap().iter().map(as_text).collect()
}

#[test]
fn split_top_level_matches_the_python_reference() {
    for case in reference()["split_top_level"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        let expected = as_texts(&case["parts"]);
        assert_eq!(parsing::split_top_level(input), expected, "split {input:?}");
    }
}

#[test]
fn call_shaped_matches_the_python_reference() {
    for case in reference()["call_shaped"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        assert_eq!(
            parsing::call_shaped(input),
            case["matches"].as_bool().unwrap(),
            "call shape {input:?}"
        );
    }
}

#[test]
fn command_shape_and_first_line_match_the_python_reference() {
    let reference = reference();
    for case in reference["looks_like_a_command"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        assert_eq!(
            parsing::looks_like_a_command(input),
            case["matches"].as_bool().unwrap(),
            "command shape {input:?}"
        );
    }
    for case in reference["first_line"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        let limit = case["limit"].as_u64().unwrap() as usize;
        assert_eq!(
            parsing::first_line_with_limit(input, limit),
            as_text(&case["output"]),
            "first line {input:?} limit {limit}"
        );
    }
}

#[test]
fn shared_prefix_and_difflib_ratios_match_the_python_reference() {
    let reference = reference();
    for case in reference["shared_prefix"].as_array().unwrap() {
        assert_eq!(
            parsing::shared_prefix(as_text(&case["a"]), as_text(&case["b"])),
            case["count"].as_u64().unwrap() as usize,
            "shared prefix {:?}/{:?}",
            as_text(&case["a"]),
            as_text(&case["b"])
        );
    }
    for case in reference["sequence_ratios"].as_array().unwrap() {
        let left = as_text(&case["a"]);
        let right = as_text(&case["b"]);
        // Recorded with repr() and parsed here rather than by serde_json, whose
        // number reader is one ULP off on some long decimals.
        let expected: f64 = as_text(&case["ratio"]).parse().unwrap();
        let expected_reverse: f64 = as_text(&case["reverse_ratio"]).parse().unwrap();
        assert_eq!(
            parsing::sequence_ratio(left, right),
            expected,
            "ratio for {left:?} / {right:?}"
        );
        assert_eq!(
            parsing::sequence_ratio(right, left),
            expected_reverse,
            "reverse ratio for {left:?} / {right:?}"
        );
    }
}

#[test]
fn close_matches_and_did_you_mean_match_the_python_reference() {
    let reference = reference();
    for case in reference["close_matches"].as_array().unwrap() {
        let word = as_text(&case["word"]);
        let candidates = as_texts(&case["candidates"]);
        let found = parsing::get_close_matches(
            word,
            &candidates,
            case["n"].as_u64().unwrap() as usize,
            case["cutoff"].as_f64().unwrap(),
        );
        assert_eq!(found, as_texts(&case["matches"]), "close matches for {word:?}");
    }

    let verbs = as_texts(&reference["verbs"]);
    for case in reference["did_you_mean"].as_array().unwrap() {
        let verb = as_text(&case["verb"]);
        assert_eq!(
            parsing::did_you_mean(verb, &verbs),
            as_text(&case["suggestion"]),
            "did you mean {verb:?}"
        );
    }
}

#[test]
fn verb_table_order_matches_the_python_processor() {
    let reference = reference();
    let mut flattened: Vec<&str> = Vec::new();
    for group in reference["verb_groups"].as_array().unwrap() {
        for verb in group["verbs"].as_array().unwrap() {
            let verb = as_text(verb);
            if !flattened.contains(&verb) {
                flattened.push(verb);
            }
        }
    }
    assert_eq!(flattened, as_texts(&reference["verbs"]));
}

#[test]
fn convenience_variables_match_the_python_reference() {
    for case in reference()["convenience"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        let expected: Vec<ConvenienceMatch> = case["matches"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| {
                let kind = match as_text(&entry["kind"]) {
                    "pc" => ConvenienceKind::Pc,
                    "gas" => ConvenienceKind::Gas,
                    "gasused" => ConvenienceKind::GasUsed,
                    "depth" => ConvenienceKind::Depth,
                    "sp" => ConvenienceKind::Sp,
                    "step" => ConvenienceKind::Step,
                    "stack" => ConvenienceKind::Stack,
                    "mem" => ConvenienceKind::Mem,
                    "storage" => ConvenienceKind::Storage,
                    "history" => ConvenienceKind::History,
                    other => panic!("unknown convenience kind {other:?}"),
                };
                let optional = |value: &Value| value.as_str().map(str::to_string);
                ConvenienceMatch {
                    start: entry["start"].as_u64().unwrap() as usize,
                    end: entry["end"].as_u64().unwrap() as usize,
                    text: as_text(&entry["text"]).to_string(),
                    token: as_text(&entry["token"]).to_string(),
                    kind,
                    stack: optional(&entry["stack"]),
                    mem: optional(&entry["mem"]),
                    storage: optional(&entry["storage"]),
                    history: optional(&entry["history"]),
                }
            })
            .collect();
        assert_eq!(
            parsing::convenience_matches(input),
            expected,
            "convenience variables in {input:?}"
        );
    }
}

#[test]
fn recover_at_path_matches_the_python_reference() {
    for case in reference()["recover_at_path"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        assert_eq!(
            parsing::recover_at_path(input),
            case["path"].as_str().map(str::to_string),
            "recover from {input:?}"
        );
    }
}

fn substitute_tokens(value: &str, root: &str, root_fwd: &str, root_noslash: &str) -> String {
    // Longest tokens first: each shorter token is a prefix of a longer one.
    value
        .replace("{root_noslash}", root_noslash)
        .replace("{root_fwd}", root_fwd)
        .replace("{root}", root)
}

#[test]
fn file_arguments_match_the_python_reference() {
    let reference = reference();
    for (index, case) in reference["expand_file_args"].as_array().unwrap().iter().enumerate() {
        if case["windows_only"].as_bool().unwrap_or(false) && !cfg!(windows) {
            continue;
        }

        let name = as_text(&case["name"]);
        let directory = std::env::temp_dir().join(format!(
            "chasm-parity-{}-{index}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory)
            .unwrap_or_else(|error| panic!("create fixture dir for {name}: {error}"));
        for (file_name, content) in case["files"].as_object().unwrap() {
            let target = directory.join(file_name);
            if let Some(parent) = target.parent() {
                std::fs::create_dir_all(parent).unwrap();
            }
            std::fs::write(&target, as_text(content).as_bytes())
                .unwrap_or_else(|error| panic!("write {file_name} for {name}: {error}"));
        }

        let root = directory.to_string_lossy().to_string();
        let root_fwd = root.replace('\\', "/");
        let root_noslash = root.replace('\\', "");
        let args: Vec<String> = as_texts(&case["args"])
            .into_iter()
            .map(|arg| substitute_tokens(arg, &root, &root_fwd, &root_noslash))
            .collect();
        let rest = substitute_tokens(as_text(&case["rest"]), &root, &root_fwd, &root_noslash);

        let outcome = parsing::expand_file_args(&args, &rest, parsing::read_text_file);
        let _ = std::fs::remove_dir_all(&directory);

        if let Some(expected) = case["error"].as_str() {
            let expected = substitute_tokens(expected, &root, &root_fwd, &root_noslash);
            assert_eq!(outcome.unwrap_err(), expected, "file error for {name}");
            continue;
        }
        let expected: Vec<String> = as_texts(&case["result"])
            .into_iter()
            .map(|value| substitute_tokens(value, &root, &root_fwd, &root_noslash))
            .collect();
        assert_eq!(outcome.unwrap(), expected, "file arguments for {name}");
    }
}

#[test]
fn result_defaults_match_the_python_dataclass() {
    let defaults = reference()["result_defaults"].clone();
    let result = CommandResult::new();
    assert_eq!(result.lines.len(), defaults["lines"].as_array().unwrap().len());
    assert_eq!(result.notice, defaults["notice"].as_str().map(str::to_string));
    assert_eq!(result.error, defaults["error"].as_str().map(str::to_string));
    assert_eq!(result.resumed, defaults["resumed"].as_bool().unwrap());
    assert_eq!(result.quit, defaults["quit"].as_bool().unwrap());
    assert_eq!(result.event.is_some(), !defaults["event"].is_null());
    assert_eq!(result.mutated, defaults["mutated"].as_bool().unwrap());
    assert_eq!(result.ok(), defaults["ok"].as_bool().unwrap());
}

#[test]
fn render_escapes_and_words_match_the_python_reference() {
    let reference = reference();
    for case in reference["escape"].as_array().unwrap() {
        let input = as_text(&case["input"]);
        assert_eq!(render::escape(input), as_text(&case["output"]), "escape {input:?}");
    }
    for case in reference["word"].as_array().unwrap() {
        let decimal = as_text(&case["value"]);
        let value: U256 = decimal.parse().unwrap_or_else(|error| panic!("parse {decimal}: {error}"));
        assert_eq!(render::word(value), as_text(&case["output"]), "word {decimal}");
    }
}

#[test]
fn help_text_matches_the_python_reference() {
    let recorded = reference()["help"].clone();
    assert_eq!(help::HELP_SUMMARY, as_text(&recorded["summary"]));

    let expected: Vec<(&str, &str)> = recorded["topics"]
        .as_array()
        .unwrap()
        .iter()
        .map(|topic| (as_text(&topic["name"]), as_text(&topic["text"])))
        .collect();
    assert_eq!(help::topics(), expected.as_slice());
    for (name, text) in &expected {
        assert_eq!(help::topic(name), Some(*text), "help topic {name:?}");
    }
    assert_eq!(help::topic("no-such-topic"), None);
    assert_eq!(help::topic("asm"), help::topic("assembly"));
    assert_eq!(help::topic("yul"), help::topic("assembly"));
    assert_eq!(help::topic("vm"), help::topic("cheatcodes"));
}
