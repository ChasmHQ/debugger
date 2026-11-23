//! Differential check of the evaluator's pure text and binding helpers.

use chasm_debugger::evaluate::EvalValue;
use chasm_debugger::evaluate::bindings::{AvailableLocal, bindings_for, declared_parameter_type, msg_bindings, rewrite_msg, unbindable_reference};
use chasm_debugger::evaluate::injection::{abi_type_of, format_value, inject, normalise_type};
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/evaluate.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse evaluate.json")
}

fn hex_decode(text: &str) -> Vec<u8> {
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

#[test]
fn normalised_types_match_the_python_reference() {
    for case in reference()["types"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        let ours = normalise_type(input);
        if let Some(expected) = case["output"].as_str() {
            assert_eq!(ours.as_deref(), Ok(expected), "normalise_type({input:?})");
        } else {
            assert_eq!(ours.as_deref().err().map(String::as_str), case["error"].as_str(), "normalise_type({input:?})");
        }
    }
    for case in reference()["abi_types"].as_array().unwrap() {
        assert_eq!(abi_type_of(case["input"].as_str().unwrap()), case["output"].as_str().unwrap());
    }
    for case in reference()["declared_parameters"].as_array().unwrap() {
        assert_eq!(declared_parameter_type(case["input"].as_str().unwrap()), case["output"].as_str().unwrap());
    }
}

#[test]
fn source_injection_matches_the_python_reference() {
    let source = "// SPDX-License-Identifier: MIT\npragma solidity ^0.8.20;\n\ncontract First {\n    uint256 x;\n}\n\ncontract Second {\n    uint256 y;\n}\n";
    for case in reference()["injections"].as_array().unwrap() {
        let range = case["range"].as_array().unwrap();
        let range = (range[0].as_i64().unwrap(), range[1].as_i64().unwrap());
        let probe = case["probe"].as_bool().unwrap();
        let parameters = case["parameters"].as_str().unwrap();
        // The fallback and missing-brace cases use their own source in the generator.
        let ours = if case["error"].is_string() {
            inject("contract A { uint x;", "x", Some("uint256"), range, probe, parameters)
        } else if range == (-1, -1) && case["output"].as_str().is_some_and(|output| output.starts_with("contract A")) {
            inject("contract A { uint x; }", "x", Some("uint256"), range, probe, parameters)
        } else {
            inject(source, case["expression"].as_str().unwrap(), case["return_type"].as_str(), range, probe, parameters)
        };
        if let Some(expected) = case["output"].as_str() {
            assert_eq!(ours.as_deref(), Ok(expected), "inject {:?}", case["expression"]);
        } else {
            assert_eq!(ours.as_deref().err().map(String::as_str), case["error"].as_str(), "inject {:?}", case["expression"]);
        }
    }
}

#[test]
fn formatted_values_match_the_python_reference() {
    for case in reference()["values"].as_array().unwrap() {
        let value = EvalValue::from_json(&case["value"]).expect("known value shape");
        assert_eq!(format_value(&value, case["abi_type"].as_str().unwrap()), case["output"].as_str().unwrap());
    }
}

fn available_local(value: &Value) -> AvailableLocal {
    AvailableLocal {
        name: value["name"].as_str().unwrap().to_string(),
        bindable: value["bindable"].as_bool().unwrap(),
        abi_type: value["abi_type"].as_str().unwrap().to_string(),
        abi_value: EvalValue::from_json(&value["abi_value"]).expect("known abi value"),
        reason: value["reason"].as_str().unwrap().to_string(),
    }
}

#[test]
fn bindings_match_the_python_reference() {
    let locals = [
        AvailableLocal { name: "amount".into(), bindable: true, abi_type: "uint256".into(), abi_value: EvalValue::Int(5), reason: String::new() },
        AvailableLocal { name: "to".into(), bindable: true, abi_type: "address".into(), abi_value: EvalValue::Text("0x2222222222222222222222222222222222222222".into()), reason: String::new() },
        AvailableLocal { name: "data".into(), bindable: false, abi_type: "bytes".into(), abi_value: EvalValue::Bytes(Vec::new()), reason: "optimized build".into() },
    ];
    for case in reference()["bindings"].as_array().unwrap() {
        let expression = case["expression"].as_str().unwrap();
        let ours = bindings_for(expression, &locals);
        let expected = case["bindings"].as_array().unwrap();
        assert_eq!(ours.len(), expected.len(), "bindings for {expression:?}");
        for (ours, expected) in ours.iter().zip(expected) {
            assert_eq!(ours.name, expected["name"].as_str().unwrap());
            assert_eq!(ours.declared_type, expected["declared_type"].as_str().unwrap());
            assert_eq!(ours.abi_type, expected["abi_type"].as_str().unwrap());
            assert_eq!(ours.value.to_json(), expected["value"], "value for {expression:?}");
            assert_eq!(ours.parameter(), expected["parameter"].as_str().unwrap());
        }
        assert_eq!(unbindable_reference(expression, &locals), case["unbindable"].as_str().map(str::to_string), "unbindable {expression:?}");
    }
}

#[test]
fn msg_rewrites_match_the_python_reference() {
    for case in reference()["rewrites"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        let (rewritten, used) = rewrite_msg(input);
        assert_eq!(rewritten, case["output"].as_str().unwrap(), "rewrite {input:?}");
        let expected: Vec<String> = case["used"].as_array().unwrap().iter().map(|field| field.as_str().unwrap().to_string()).collect();
        assert_eq!(used, expected, "used fields {input:?}");
    }
    for case in reference()["msg_bindings"].as_array().unwrap() {
        let calldata = hex_decode(case["calldata"].as_str().unwrap());
        let fields: Vec<String> = case["fields"].as_array().unwrap().iter().map(|field| field.as_str().unwrap().to_string()).collect();
        let ours = msg_bindings(&calldata, &fields);
        let expected = case["bindings"].as_array().unwrap();
        assert_eq!(ours.len(), expected.len());
        for (ours, expected) in ours.iter().zip(expected) {
            assert_eq!(ours.name, expected["name"].as_str().unwrap());
            assert_eq!(ours.declared_type, expected["declared_type"].as_str().unwrap());
            assert_eq!(ours.abi_type, expected["abi_type"].as_str().unwrap());
            assert_eq!(ours.value.to_json(), expected["value"]);
        }
    }
}
