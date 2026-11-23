//! Differential replay of a scripted breakpoint/watchpoint session against the
//! recorded Python reference.

use chasm_debugger::breakpoints::{Breakpoint, BreakpointSet, Watchpoint};
use revm::primitives::U256;
use serde_json::{Value, json};

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/modules.json");
    let bytes = std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    serde_json::from_slice(&bytes).expect("parse modules.json")
}

fn pcs(value: &Value) -> Vec<usize> {
    value.as_array().unwrap().iter().map(|pc| pc.as_u64().unwrap() as usize).collect()
}

fn opt_string(value: &Value) -> Option<String> {
    value.as_str().map(str::to_string)
}

fn run(op: &Value, set: &mut BreakpointSet) -> Value {
    match op["op"].as_str().unwrap() {
        "add_line" => json!(set.add_line(
            op["location"].as_str().unwrap(),
            op["file_id"].as_i64().unwrap(),
            op["line"].as_u64().unwrap() as usize,
            pcs(&op["pcs"]),
            op["temporary"].as_bool().unwrap(),
            opt_string(&op["condition"]),
            opt_string(&op["contract"]),
        )),
        "add_function" => json!(set.add_function(
            op["location"].as_str().unwrap(),
            op["file_id"].as_i64().unwrap(),
            op["line"].as_u64().unwrap() as usize,
            pcs(&op["pcs"]),
            op["temporary"].as_bool().unwrap(),
            opt_string(&op["condition"]),
            opt_string(&op["contract"]),
        )),
        "add_pc" => json!(set.add_pc(op["pc"].as_u64().unwrap() as usize, op["temporary"].as_bool().unwrap(), opt_string(&op["condition"]))),
        "add_opcode" => json!(set.add_opcode(op["mnemonic"].as_str().unwrap(), op["temporary"].as_bool().unwrap(), opt_string(&op["condition"]))),
        "add_watch" => json!(set.add_watch(
            op["expression"].as_str().unwrap(),
            op["kind"].as_str().unwrap(),
            op["mode"].as_str().unwrap(),
            op["address"].as_str().map(|address| (0..address.len()).step_by(2).map(|index| u8::from_str_radix(&address[index..index + 2], 16).unwrap()).collect()),
            op["slot"].as_u64().map(U256::from),
            op["offset"].as_u64(),
            op["size"].as_u64().unwrap(),
        )),
        "match" => json!(set.matching(
            op["pc"].as_u64().unwrap() as usize,
            op["mnemonic"].as_str().unwrap(),
            op["file_id"].as_i64().unwrap(),
            op["line"].as_u64().unwrap() as usize,
            op["contract"].as_str(),
        )),
        "resolve_pending" => json!(set.resolve_pending(op["file_id"].as_i64().unwrap(), op["line"].as_u64().unwrap() as usize, &pcs(&op["pcs"]))),
        "set_enabled" => json!(set.set_enabled(op["number"].as_u64(), op["enabled"].as_bool().unwrap())),
        "remove" => json!(set.remove(op["number"].as_u64().unwrap())),
        "clear" => {
            set.clear();
            Value::Null
        }
        other => panic!("unknown breakpoint op {other}"),
    }
}

fn breakpoint_json(breakpoint: &Breakpoint) -> Value {
    json!({
        "number": breakpoint.number,
        "kind": breakpoint.kind,
        "location": breakpoint.location,
        "enabled": breakpoint.enabled,
        "temporary": breakpoint.temporary,
        "condition": breakpoint.condition,
        "ignore_count": breakpoint.ignore_count,
        "hit_count": breakpoint.hit_count,
        "file_id": breakpoint.file_id,
        "line": breakpoint.line,
        "pcs": breakpoint.pcs.iter().copied().collect::<Vec<_>>(),
        "opcode": breakpoint.opcode,
        "contract": breakpoint.contract,
        "pending": breakpoint.pending,
        "condition_error": breakpoint.condition_error,
        "describe": breakpoint.describe(),
    })
}

fn watchpoint_json(watchpoint: &Watchpoint) -> Value {
    json!({
        "number": watchpoint.number,
        "kind": watchpoint.kind,
        "expression": watchpoint.expression,
        "mode": watchpoint.mode,
        "enabled": watchpoint.enabled,
        "hit_count": watchpoint.hit_count,
        "address": watchpoint.address.as_ref().map(|address| address.iter().map(|byte| format!("{byte:02x}")).collect::<String>()),
        "slot": watchpoint.slot.map(|slot| u64::try_from(slot).map(Value::from).unwrap_or_else(|_| Value::String(slot.to_string()))),
        "offset": watchpoint.offset,
        "size": watchpoint.size,
        "describe": watchpoint.describe(),
    })
}

fn state_json(set: &BreakpointSet) -> Value {
    json!({
        "listing": set.listing(),
        "breakpoints": set.breakpoints().values().map(breakpoint_json).collect::<Vec<_>>(),
        "watchpoints": set.watchpoints().values().map(watchpoint_json).collect::<Vec<_>>(),
        "is_empty": set.is_empty(),
        "has_watchpoints": set.has_watchpoints(),
    })
}

#[test]
fn breakpoint_script_matches_the_python_reference() {
    let mut set = BreakpointSet::new();
    for (index, step) in reference()["breakpoints"]["steps"].as_array().unwrap().iter().enumerate() {
        let op = &step["op"];
        let result = run(op, &mut set);
        assert_eq!(result, step["result"], "result of step {index} ({})", op["op"]);
        assert_eq!(state_json(&set), step["state"], "state after step {index} ({})", op["op"]);
    }
}
