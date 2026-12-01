//! Differential gate for the cheatcode engine against `tests/parity/reference/cheats.json`.
//!
//! The corpus calls every registered selector once, then the error paths and every
//! assertion formatting branch, against a fake chain identical to `MemoryHost`. Each
//! case records the resulting state, so prank persistence, nonces, environment changes
//! and the Python RNG sequence are compared too.

use chasm_debugger::abi::AbiType;
use chasm_debugger::cheatcodes::{
    ArgValue, CheatArg, CheatState, FmtValue, MemoryHost, all_specs, apply_cheat, cheat_name, encode_cheat_call, format_cheat_result, fmt_value, listing, parse_cheat_arg,
    registry_size, selector,
};
use num_bigint::BigInt;
use revm::primitives::Address;
use serde_json::{Value, json};

mod common;
use common::hex_decode;

fn address(text: &str) -> Address {
    Address::from_slice(&hex_decode(text))
}

fn snapshot(cheats: &CheatState, host: &MemoryHost) -> Value {
    let prank = match &cheats.prank {
        None => Value::Null,
        Some(prank) => json!({
            "caller": prank.caller.map(|caller| hex_lower(caller.as_slice())),
            "new_sender": hex_lower(prank.new_sender.as_slice()),
            "persistent": prank.persistent,
            "new_origin": prank.new_origin.map(|origin| hex_lower(origin.as_slice())),
            "delegate": prank.delegate,
        }),
    };
    json!({
        "balances": host.balances.iter().map(|(address, value)| json!([hex_lower(address.as_slice()), value.to_string()])).collect::<Vec<_>>(),
        "code": host.code.iter().map(|(address, code)| json!([hex_lower(address.as_slice()), hex_lower(code)])).collect::<Vec<_>>(),
        "nonces": host.nonces.iter().map(|(address, value)| json!([hex_lower(address.as_slice()), value.to_string()])).collect::<Vec<_>>(),
        "storage": host.storage.iter().map(|((address, slot), value)| json!([hex_lower(address.as_slice()), slot.to_string(), value.to_string()])).collect::<Vec<_>>(),
        "warm": host.warm.iter().map(|(address, slot)| json!([hex_lower(address.as_slice()), slot.to_string()])).collect::<Vec<_>>(),
        "block": {
            "number": host.block_number.to_string(),
            "timestamp": host.timestamp.to_string(),
            "base_fee": host.base_fee.to_string(),
            "chain_id": host.chain_id.to_string(),
            "coinbase": hex_lower(host.coinbase.as_slice()),
            "prevrandao": hex_lower(&host.prevrandao),
            "difficulty": host.difficulty.to_string(),
        },
        "env": host.env.iter().map(|(name, value)| json!([name, value])).collect::<Vec<_>>(),
        "labels": cheats.labels.iter().map(|(address, label)| json!([hex_lower(address.as_slice()), label])).collect::<Vec<_>>(),
        "prank": prank,
        "seed": cheats.seed.to_string(),
        "console_lines": cheats.console_lines,
    })
}

fn hex_lower(bytes: &[u8]) -> String {
    chasm_debugger::artifact::hex_lower(bytes)
}

fn type_name(abi_type: &AbiType) -> String {
    match abi_type {
        AbiType::Uint(bits) => format!("uint{bits}"),
        AbiType::Int(bits) => format!("int{bits}"),
        AbiType::Bool => "bool".to_string(),
        AbiType::Address => "address".to_string(),
        AbiType::FixedBytes(size) => format!("bytes{size}"),
        AbiType::Bytes => "bytes".to_string(),
        AbiType::String => "string".to_string(),
        AbiType::Array(inner) => format!("{}[]", type_name(inner)),
        AbiType::FixedArray(inner, length) => format!("{}[{length}]", type_name(inner)),
        AbiType::Tuple(members) => format!("({})", members.iter().map(type_name).collect::<Vec<_>>().join(",")),
    }
}

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/cheats.json");
    serde_json::from_slice(&std::fs::read(path).expect("read cheats.json")).expect("parse cheats.json")
}

#[test]
fn registry_and_listing_match_python() {
    let reference = reference();
    assert_eq!(registry_size() as u64, reference["registry_size"].as_u64().unwrap(), "registry size");
    let specs = reference["specs"].as_array().unwrap();
    let ours = all_specs();
    assert_eq!(ours.len(), specs.len(), "spec count");
    for (spec, expected) in ours.iter().zip(specs) {
        assert_eq!(spec.name, expected["name"].as_str().unwrap(), "name");
        assert_eq!(spec.signature, expected["signature"].as_str().unwrap(), "signature");
        assert_eq!(hex_lower(&selector(&spec.signature)), expected["selector"].as_str().unwrap(), "selector for {}", spec.signature);
        let arg_types: Vec<String> = spec.arg_types.iter().map(type_name).collect();
        assert_eq!(arg_types, expected["arg_types"].as_array().unwrap().iter().map(|value| value.as_str().unwrap().to_string()).collect::<Vec<_>>(), "args of {}", spec.signature);
        let ret_types: Vec<String> = spec.ret_types.iter().map(type_name).collect();
        assert_eq!(ret_types, expected["ret_types"].as_array().unwrap().iter().map(|value| value.as_str().unwrap().to_string()).collect::<Vec<_>>(), "rets of {}", spec.signature);
        assert_eq!(spec.doc, expected["doc"].as_str().unwrap(), "doc of {}", spec.signature);
        assert_eq!(spec.family, expected["family"].as_str().unwrap(), "family of {}", spec.signature);
    }
    let rows = reference["listing"].as_array().unwrap();
    let ours = listing();
    assert_eq!(ours.len(), rows.len(), "listing rows");
    for (row, expected) in ours.iter().zip(rows) {
        assert_eq!(row.name, expected["name"].as_str().unwrap());
        assert_eq!(row.signature, expected["signature"].as_str().unwrap());
        assert_eq!(row.doc, expected["doc"].as_str().unwrap());
    }
    assert_eq!(reference["covered_selectors"].as_u64().unwrap(), registry_size() as u64, "every selector was called");
}

#[test]
fn cases_replay_the_python_engine() {
    let reference = reference();
    let mut host = MemoryHost::new();
    for pair in reference["initial_state"]["env"].as_array().unwrap() {
        host.env.insert(pair[0].as_str().unwrap().to_string(), pair[1].as_str().unwrap().to_string());
    }
    let mut cheats = CheatState::new();
    assert_eq!(snapshot(&cheats, &host), reference["initial_state"], "initial state");
    let cases = reference["cases"].as_array().unwrap();
    assert!(cases.len() > 300, "cheat corpus shrank");
    for (index, case) in cases.iter().enumerate() {
        let calldata = hex_decode(case["calldata"].as_str().unwrap());
        let caller = case["caller"].as_str().map(address);
        let outcome = apply_cheat(&mut cheats, &mut host, &calldata, caller);
        match case["error"].as_str() {
            None => {
                let output = outcome.unwrap_or_else(|error| panic!("case {index} unexpectedly failed: {error}"));
                assert_eq!(hex_lower(&output), case["output"].as_str().unwrap(), "output of case {index}");
            }
            Some(expected) => {
                let error = outcome.expect_err(&format!("case {index} should have failed"));
                assert_eq!(error.to_string(), expected, "error of case {index}");
            }
        }
        assert_eq!(snapshot(&cheats, &host), case["state_after"], "state after case {index}");
    }
}

fn fmt_json(value: &Value) -> FmtValue {
    match value["kind"].as_str().unwrap() {
        "int" => FmtValue::Int(value["value"].as_str().unwrap().parse::<BigInt>().unwrap()),
        "bool" => FmtValue::Bool(value["value"].as_bool().unwrap()),
        "bytes" => FmtValue::Bytes(hex_decode(value["value"].as_str().unwrap())),
        "text" => FmtValue::Text(value["value"].as_str().unwrap().to_string()),
        "list" => FmtValue::List(value["value"].as_array().unwrap().iter().map(fmt_json).collect()),
        other => panic!("unknown fmt kind {other}"),
    }
}

#[test]
fn fmt_cheat_names_and_args_match_python() {
    let reference = reference();

    for case in reference["fmt_cases"].as_array().unwrap() {
        let value = fmt_json(&case["value"]);
        let decimals = case["decimals"].as_u64();
        assert_eq!(fmt_value(&value, decimals), case["rendered"].as_str().unwrap(), "fmt of {}", case["value"]);
    }

    for case in reference["cheat_name_cases"].as_array().unwrap() {
        let calldata = hex_decode(case["calldata"].as_str().unwrap());
        assert_eq!(cheat_name(&calldata), case["name"].as_str(), "cheat_name of {}", case["calldata"]);
    }

    for case in reference["args_parse"].as_array().unwrap() {
        let text = case["text"].as_str().unwrap();
        let parsed = parse_cheat_arg(text);
        let (kind, value) = match &parsed {
            ArgValue::Bool(flag) => ("bool", json!(flag)),
            ArgValue::Int(number) => ("int", json!(number.to_string())),
            ArgValue::Text(text) => ("text", json!(text)),
            other => panic!("a literal parsed as {other:?}"),
        };
        assert_eq!(kind, case["kind"].as_str().unwrap(), "parse kind of {text:?}");
        assert_eq!(value, case["value"], "parse value of {text:?}");
        assert_eq!(chasm_debugger::cheatcodes::is_cheat_literal(text), case["literal"].as_bool().unwrap(), "literal of {text:?}");
    }

    for case in reference["args_encode"].as_array().unwrap() {
        let values: Vec<CheatArg> = case["args"]
            .as_array()
            .unwrap()
            .iter()
            .map(|arg| match arg["kind"].as_str().unwrap() {
                "bool" => CheatArg::plain(ArgValue::Bool(arg["value"].as_bool().unwrap())),
                "int" => CheatArg::plain(ArgValue::Int(arg["value"].as_str().unwrap().parse::<BigInt>().unwrap())),
                "text" => CheatArg::plain(ArgValue::Text(arg["value"].as_str().unwrap().to_string())),
                other => panic!("unknown arg kind {other}"),
            })
            .collect();
        let name = case["name"].as_str().unwrap();
        let outcome = encode_cheat_call(name, &values);
        match case["error"].as_str() {
            None => {
                let calldata = outcome.unwrap_or_else(|error| panic!("encode {name} failed: {error}"));
                assert_eq!(hex_lower(&calldata), case["calldata"].as_str().unwrap(), "encode {name}");
            }
            Some(expected) => {
                let error = outcome.expect_err(&format!("encode {name} should have failed"));
                assert_eq!(error.to_string(), expected, "encode error for {name}");
            }
        }
    }

    fn typed_value(value: &Value) -> ArgValue {
        match value["kind"].as_str().unwrap() {
            "none" => ArgValue::None,
            "bool" => ArgValue::Bool(value["value"].as_bool().unwrap()),
            "int" => ArgValue::Int(value["value"].as_str().unwrap().parse::<BigInt>().unwrap()),
            "bytes" => ArgValue::Bytes(hex_decode(value["value"].as_str().unwrap())),
            "list" => ArgValue::List(value["value"].as_array().unwrap().iter().map(typed_value).collect()),
            "text" => ArgValue::Text(value["value"].as_str().unwrap().to_string()),
            other => panic!("unknown value kind {other}"),
        }
    }
    let typed = reference["args_typed"].as_array().unwrap();
    assert!(typed.len() >= 45, "typed corpus shrank");
    for case in typed {
        let values: Vec<CheatArg> = case["args"]
            .as_array()
            .unwrap()
            .iter()
            .map(|arg| CheatArg {
                value: typed_value(&arg["value"]),
                abi_type: arg["abi_type"].as_str().map(str::to_string),
                text: arg["text"].as_str().unwrap().to_string(),
                note: arg["note"].as_str().unwrap().to_string(),
            })
            .collect();
        let name = case["name"].as_str().unwrap();
        let outcome = encode_cheat_call(name, &values).map(|calldata| hex_lower(&calldata)).map_err(|error| error.to_string());
        let expected = match case["error"].as_str() {
            None => Ok(case["calldata"].as_str().unwrap().to_string()),
            Some(error) => Err(error.to_string()),
        };
        assert_eq!(outcome, expected, "typed encode {name} {}", case["args"]);
    }

    for case in reference["args_format"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let output = hex_decode(case["output"].as_str().unwrap());
        let outcome = format_cheat_result(name, &output);
        match case["error"].as_str() {
            None => assert_eq!(outcome.unwrap_or_else(|error| panic!("format {name} failed: {error}")), case["rendered"].as_str().unwrap(), "format {name}"),
            Some(expected) => {
                let error = outcome.expect_err(&format!("format {name} should have failed"));
                assert_eq!(error.to_string(), expected, "format error for {name}");
            }
        }
    }
}
