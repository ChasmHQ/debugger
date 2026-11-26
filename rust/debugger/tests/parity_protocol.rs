//! Differential gate for the worker's wire protocol: every validator in
//! `web/protocol.py`, and the JSONL loop of `web_service.serve`, against
//! `tests/parity/reference/protocol.json`.

use std::collections::BTreeMap;

use chasm_debugger::web::jsonl::{Dispatcher, handle_line, parse_request, response_lines, serve};
use chasm_debugger::web::protocol as p;
use revm::primitives::U256;
use serde_json::{Map, Value, json};

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/protocol.json");
    serde_json::from_slice(&std::fs::read(path).expect("read protocol.json")).expect("parse protocol.json")
}

/// Rebuild the Python value the generator tagged.
fn untag(value: &Value) -> Value {
    let Some(kind) = value.get("type").and_then(Value::as_str) else { return value.clone() };
    match kind {
        "int" => {
            let text = value["value"].as_str().unwrap();
            serde_json::from_str(text).unwrap_or_else(|_| Value::String(text.to_string()))
        }
        "float" => serde_json::from_str(value["value"].as_str().unwrap()).unwrap(),
        "dict" => {
            let mut object = Map::new();
            for entry in value["entries"].as_array().unwrap() {
                object.insert(entry[0].as_str().unwrap().to_string(), untag(&entry[1]));
            }
            Value::Object(object)
        }
        "list" => Value::Array(value["items"].as_array().unwrap().iter().map(untag).collect()),
        _ => value.clone(),
    }
}

fn params_of(value: &Value) -> Map<String, Value> {
    match untag(value) {
        Value::Object(object) => object,
        _ => Map::new(),
    }
}

fn strings(value: &Value) -> Vec<String> {
    match untag(value) {
        Value::Array(items) => items.iter().filter_map(|item| item.as_str().map(str::to_string)).collect(),
        _ => Vec::new(),
    }
}

fn jsonable(value: Value) -> Value {
    match value {
        Value::Array(_) => value,
        other => other,
    }
}

fn run_case(case: &Value) -> Value {
    let args = untag(&case["args"]);
    let result = match case["fn"].as_str().unwrap() {
        "fields" => {
            let allowed = strings(&args["allowed"]);
            let required = strings(&args["required"]);
            let allowed: Vec<&str> = allowed.iter().map(String::as_str).collect();
            let required: Vec<&str> = required.iter().map(String::as_str).collect();
            p::fields(&params_of(&args["params"]), &allowed, &required).map(|_| Value::Null)
        }
        "text" => {
            let limit = args["limit"].as_u64().map(|limit| limit as usize).unwrap_or(p::MAX_TEXT);
            p::text(&params_of(&args["params"]), args["key"].as_str().unwrap(), limit).map(Value::String)
        }
        "choice" => {
            let options = strings(&args["options"]);
            let options: Vec<&str> = options.iter().map(String::as_str).collect();
            p::choice(&params_of(&args["params"]), args["key"].as_str().unwrap(), &options).map(Value::String)
        }
        "boolean" => {
            let default = args["default"].as_bool().unwrap_or(false);
            p::boolean(&params_of(&args["params"]), args["key"].as_str().unwrap(), default).map(Value::Bool)
        }
        "integer" => {
            let maximum = args["maximum"].as_i64().unwrap();
            let minimum = args["minimum"].as_i64().unwrap_or(0);
            let strings_allowed = args["strings"].as_bool().unwrap_or(false);
            p::integer(&untag(&args["value"]), args["key"].as_str().unwrap(), maximum, minimum, strings_allowed).map(|value| json!(value))
        }
        "word" => p::word(&untag(&args["value"]), "value").map(|word| json!(word.to_string())),
        "hex_data" => {
            let size = args["size"].as_u64().map(|size| size as usize);
            let maximum = args["maximum"].as_u64().map(|maximum| maximum as usize).unwrap_or(65_536);
            p::hex_data(&untag(&args["value"]), args["key"].as_str().unwrap(), size, maximum).map(Value::String)
        }
        "unique_object" => {
            let pairs: Vec<(String, Value)> = args["pairs"]
                .as_array()
                .unwrap()
                .iter()
                .map(|pair| (pair[0].as_str().unwrap().to_string(), untag(&pair[1])))
                .collect();
            p::unique_object(pairs).map(|object| Value::Object(object.into_iter().collect()))
        }
        "json_value" => p::json_value(&untag(&args["value"])),
        other => panic!("unknown validator {other}"),
    };
    match result {
        Ok(value) => json!({"ok": jsonable(value)}),
        Err(error) => json!({"error": {"code": error.code, "message": error.message}}),
    }
}

fn untag_outcome(value: &Value) -> Value {
    match value.get("ok") {
        Some(ok) => json!({"ok": untag(ok)}),
        None => value.clone(),
    }
}

#[test]
fn validators_match_the_python_protocol() {
    let reference = reference();
    let constants = &reference["constants"];
    assert_eq!(p::PROTOCOL, constants["protocol"].as_str().unwrap());
    assert_eq!(p::MAX_REQUEST_BYTES as u64, constants["max_request"].as_u64().unwrap());
    assert_eq!(p::MAX_RESPONSE_BYTES as u64, constants["max_response"].as_u64().unwrap());
    assert_eq!(p::MAX_ITEMS as u64, constants["max_items"].as_u64().unwrap());
    assert_eq!(p::MAX_TEXT as u64, constants["max_text"].as_u64().unwrap());
    assert_eq!(p::MAX_MEMORY as u64, constants["max_memory"].as_u64().unwrap());
    assert_eq!(p::MAX_SAFE_INTEGER, constants["max_safe_integer"].as_i64().unwrap());
    let cases = reference["validators"].as_array().unwrap();
    assert!(cases.len() > 75, "validator corpus shrank");
    for case in cases {
        let ours = run_case(case);
        // Word results are decimal strings on both sides.
        let expected = untag_outcome(&case["outcome"]);
        assert_eq!(ours, expected, "case {case}");
    }
}

/// The service's front-end validation, as recorded from the real `WebService`: these
/// methods answer without a chain, so the framing gate can use them. The driver-backed
/// methods are the service port's own gate.
struct RecordedService {
    closed: bool,
    active: bool,
}

impl RecordedService {
    fn new() -> Self {
        Self { closed: false, active: false }
    }
}

impl Dispatcher for RecordedService {
    fn dispatch(&mut self, request: Value) -> Result<Value, p::WebError> {
        let Value::Object(mut request) = request else {
            return Err(p::WebError::new("invalid_request", "request must contain exactly id, method and params"));
        };
        let keys: Vec<&str> = request.keys().map(String::as_str).collect();
        if keys.len() != 3 || !keys.contains(&"id") || !keys.contains(&"method") || !keys.contains(&"params") {
            return Err(p::WebError::new("invalid_request", "request must contain exactly id, method and params"));
        }
        match request.remove("id") {
            Some(Value::String(id)) if !id.is_empty() && id.chars().count() <= 256 => {}
            _ => return Err(p::WebError::new("invalid_request", "id must be a nonempty string of at most 256 characters")),
        }
        let (Some(Value::String(method)), Some(Value::Object(params))) = (request.remove("method"), request.remove("params")) else {
            return Err(p::WebError::new("invalid_request", "method must be a string and params an object"));
        };
        match method.as_str() {
            "hello" => {
                p::fields(&params, &[], &[])?;
                Ok(json!({
                    "protocol": p::PROTOCOL,
                    "engine_version": "<host>",
                    "package_version": "<host>",
                    "capabilities": {"modes": ["fork", "foundry", "offline", "replay"], "pause": false},
                }))
            }
            "start" => {
                let mode = p::choice(&params, "mode", &["offline", "replay", "fork", "foundry", "local"])?;
                if mode == "local" {
                    return Err(p::WebError::new("invalid_params", "unsupported mode"));
                }
                Err(p::WebError::new("operation_failed", "no target"))
            }
            "shutdown" => {
                self.closed = true;
                Ok(json!({"shutdown": true}))
            }
            "snapshot" | "navigate" | "breakpoint" | "evaluate" | "mutate" | "command" | "export_capture" => {
                if !self.active {
                    return Err(p::WebError::new("no_session", "start a debug session first"));
                }
                Err(p::WebError::new("operation_failed", "no target"))
            }
            _ => Err(p::WebError::new("unknown_method", "unsupported web debugger method")),
        }
    }

    fn closed(&self) -> bool {
        self.closed
    }

    fn stop(&mut self) {}
}

fn parse_recorded(line: &str) -> Value {
    serde_json::from_str(line).expect("recorded response is JSON")
}

#[test]
fn jsonl_framing_matches_the_python_worker() {
    let reference = reference();
    let framing = &reference["framing"];
    let requests: Vec<String> = framing["requests"].as_array().unwrap().iter().map(|line| line.as_str().unwrap().to_string()).collect();
    let expected: Vec<Value> = framing["responses"].as_array().unwrap().iter().map(|line| parse_recorded(line.as_str().unwrap())).collect();

    let mut service = RecordedService::new();
    let mut input: Vec<u8> = Vec::new();
    for request in &requests {
        input.extend_from_slice(request.as_bytes());
        input.push(b'\n');
    }
    let mut output: Vec<u8> = Vec::new();
    serve(&mut std::io::Cursor::new(input), &mut output, &mut service).expect("serve");
    let ours: Vec<Value> = String::from_utf8(output).unwrap().lines().map(parse_recorded).collect();
    assert_eq!(ours.len(), expected.len(), "response count");
    for (index, (ours, expected)) in ours.iter().zip(&expected).enumerate() {
        assert_eq!(ours, expected, "response {index} for request {:?}", requests.get(index));
    }
    assert_eq!(framing["code"].as_i64().unwrap(), 0);

    // One oversize line is drained to its newline; the next request is still answered.
    let oversize = format!("{{\"id\":\"big1\",\"method\":\"echo\",\"params\":{{\"x\":\"{}\"}}}}", "z".repeat(p::MAX_REQUEST_BYTES + 10));
    let mut input = Vec::new();
    input.extend_from_slice(oversize.as_bytes());
    input.push(b'\n');
    input.extend_from_slice(b"{\"id\":\"after\",\"method\":\"hello\",\"params\":{}}\n");
    let mut service = RecordedService::new();
    let mut output = Vec::new();
    serve(&mut std::io::Cursor::new(input), &mut output, &mut service).expect("serve");
    let ours: Vec<Value> = String::from_utf8(output).unwrap().lines().map(parse_recorded).collect();
    let expected: Vec<Value> = framing["oversize"]["responses"].as_array().unwrap().iter().map(|line| parse_recorded(line.as_str().unwrap())).collect();
    assert_eq!(ours, expected, "oversize framing");

    // Shutdown stops the loop before the next line is read.
    let mut service = RecordedService::new();
    let mut output = Vec::new();
    serve(&mut std::io::Cursor::new(b"{\"id\":\"s\",\"method\":\"shutdown\",\"params\":{}}\n{\"id\":\"never\",\"method\":\"hello\",\"params\":{}}\n"), &mut output, &mut service).expect("serve");
    let ours: Vec<Value> = String::from_utf8(output).unwrap().lines().map(parse_recorded).collect();
    let expected: Vec<Value> = framing["shutdown"]["responses"].as_array().unwrap().iter().map(|line| parse_recorded(line.as_str().unwrap())).collect();
    assert_eq!(ours, expected, "shutdown framing");
}

#[test]
fn strict_parsing_rejects_what_python_rejects() {
    assert!(parse_request("{\"a\":1,\"a\":2}").is_err());
    assert!(parse_request("{\"x\":NaN}").is_err());
    assert!(parse_request("{\"x\":Infinity}").is_err());
    assert!(parse_request("{\"outer\":{\"k\":1,\"k\":2}}").is_err());
    assert!(parse_request("{\"id\":\"1\",\"method\":\"hello\",\"params\":{}}").is_ok());
    // A tail line still answers a readable request id.
    let mut service = RecordedService::new();
    let response = handle_line(b"{\"id\":\"7\",\"method\":\"hello\",\"params\":{}}", &mut service);
    let value: Value = serde_json::from_slice(&response).unwrap();
    assert_eq!(value["id"], json!("7"));
    let mut service = RecordedService::new();
    let lines = response_lines(b"{\"id\":\"8\",\"method\":\"hello\",\"params\":{}}\n", &mut service);
    assert_eq!(lines.len(), 1);
}

#[test]
fn words_are_bounded_values() {
    assert_eq!(p::word(&json!("0x10"), "v").unwrap(), U256::from(16u8));
    assert_eq!(p::word(&json!("115792089237316195423570985008687907853269984665640564039457584007913129639935"), "v").unwrap(), U256::MAX);
    assert!(p::word(&json!("115792089237316195423570985008687907853269984665640564039457584007913129639936"), "v").is_err());
    let _ = BTreeMap::<u8, u8>::new();
}
