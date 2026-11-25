//! Differential gate for the session inspect API against
//! `tests/parity/reference/inspect.json` (`tests/parity/gen_inspect_reference.py`).

use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, TransactionRequest};
use revm::primitives::{Address, Bytes, U256};
use serde_json::{Value, json};

mod common;
use common::*;

fn parity_dir() -> std::path::PathBuf {
    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference")
}

fn transaction(request: &Value) -> TransactionRequest {
    let data = hex_decode(request["data"].as_str().unwrap());
    let mut transaction = match request["to"].as_str() {
        Some(to) => TransactionRequest::call(DEFAULT_CALLER, address(to), data),
        None => TransactionRequest::create(DEFAULT_CALLER, data),
    };
    transaction.gas_limit = 30_000_000;
    transaction.value = decimal(&request["value"]);
    transaction
}

fn hex(bytes: &[u8]) -> Value {
    json!(format!("0x{}", hex_lower(bytes)))
}

fn number(value: impl ToString) -> Value {
    json!(value.to_string())
}

/// The generator passes `"#N"` for an int and a bare JSON number where Python got one.
fn int_arg(arg: &Value) -> U256 {
    match arg.as_u64() {
        Some(value) => U256::from(value),
        None => U256::from_str_radix(&arg.as_str().unwrap()[1..], 10).unwrap(),
    }
}

fn usize_arg(arg: &Value) -> usize {
    int_arg(arg).to::<usize>()
}

fn address_arg(arg: &Value) -> Address {
    address(arg.as_str().unwrap())
}

/// Python's snapshot_json with every int shown as a decimal string, as `jsonable` does
/// for the resnapshot op.
fn stringify_ints(value: Value) -> Value {
    match value {
        Value::Number(number) => json!(number.to_string()),
        Value::Array(items) => Value::Array(items.into_iter().map(stringify_ints).collect()),
        Value::Object(map) => Value::Object(map.into_iter().map(|(key, item)| (key, stringify_ints(item))).collect()),
        other => other,
    }
}

fn call(session: &mut LiveSession, call: &Value) -> Result<Value, String> {
    let args = call["args"].as_array().cloned().unwrap_or_default();
    let frame = call["frame"].as_u64().map(|frame| frame as usize);
    let kwargs = &call["kwargs"];
    let internal = kwargs["internal_index"].as_u64().map(|index| index as usize);
    match call["op"].as_str().unwrap() {
        "frame_info" => session.frame_info(frame).map(|info| {
            json!({
                "depth": number(info.depth), "kind": info.kind, "address": hex(info.address.as_slice()),
                "code_address": hex(info.code_address.as_slice()), "sender": hex(info.sender.as_slice()),
                "value": number(info.value), "calldata": hex(&info.calldata), "is_static": info.is_static,
                "artifact": info.artifact, "internal": info.internal, "gas_remaining": number(info.gas_remaining),
            })
        }),
        "disassembly" => {
            let before = args.first().map(usize_arg).unwrap_or(6);
            let after = args.get(1).map(usize_arg).unwrap_or(18);
            let pc = args.get(2).map(usize_arg);
            session.disassembly(before, after, pc, frame).map(|rows| {
                Value::Array(rows.into_iter().map(|row| json!({"pc": number(row.pc), "text": row.text, "current": row.current, "line": number(row.line), "jumpdest": row.jumpdest})).collect())
            })
        }
        "locals" => session.locals(internal, frame).map(|rows| {
            Value::Array(
                rows.into_iter()
                    .map(|row| json!({"name": row.name, "type": row.type_label, "value": row.value, "available": row.available, "reason": row.reason, "kind": row.kind, "position": row.position.map(number), "writable": row.writable}))
                    .collect(),
            )
        }),
        "read_memory" => session.read_memory(usize_arg(&args[0]), usize_arg(&args[1]), frame).map(|data| hex(&data)),
        "read_code" => session.read_code(address_arg(&args[0]), frame).map(|code| hex(&code)),
        "read_balance" => session.read_balance(address_arg(&args[0]), frame).map(number),
        "read_nonce" => session.read_nonce(address_arg(&args[0]), frame).map(number),
        "logs" => session.logs(frame).map(|logs| {
            Value::Array(logs.into_iter().map(|(address, topics, data)| json!([hex(address.as_slice()), topics.into_iter().map(number).collect::<Vec<_>>(), hex(&data)])).collect())
        }),
        "is_warm" => session.is_warm(int_arg(&args[0]), args.get(1).map(address_arg), frame).map(Value::Bool),
        "find_needle" => session.find_needle(args[0].as_str().unwrap(), args.get(1).map(usize_arg), frame).map(|found| {
            json!({
                "hits": found.hits.into_iter().map(|hit| json!({
                    "pc": number(hit.pc), "instruction_aligned": hit.instruction_aligned, "jumpdest": hit.jumpdest,
                    "nearest_jumpdest": hit.nearest_jumpdest.map(number), "text": hit.text, "line": number(hit.line),
                })).collect::<Vec<_>>(),
                "total": number(found.total),
                "code_size": number(found.code_size),
            })
        }),
        "read_storage" => session.read_storage_at(int_arg(&args[0]), args.get(1).map(address_arg), frame).map(number),
        "read_transient" => session.read_transient(int_arg(&args[0]), args.get(1).map(address_arg), frame).map(|word| hex(&word)),
        "write_storage" => session.write_storage_at(int_arg(&args[0]), int_arg(&args[1]), args.get(2).map(address_arg), frame).map(number),
        "write_balance" => session.write_balance(address_arg(&args[0]), int_arg(&args[1]), frame).map(number),
        "write_local" => session.write_local(args[0].as_str().unwrap(), int_arg(&args[1]), internal, frame).map(|(name, display)| json!({"name": name, "display": display})),
        "write_stack" => session.write_stack(usize_arg(&args[0]), int_arg(&args[1]), frame).map(number),
        "write_memory" => session.write_memory_at(usize_arg(&args[0]), hex_decode(args[1].as_str().unwrap()), frame).map(number),
        "set_gas" => session.set_gas_at(usize_arg(&args[0]) as u64, frame).map(number),
        "set_pc" => session.set_pc_at(usize_arg(&args[0]), frame).map(number),
        "reseat_frame" => session
            .reseat_frame(kwargs["entry_sp"].as_i64(), kwargs["push"].as_bool().unwrap_or(false), frame)
            .map(|(name, entry_sp, depth)| json!({"name": name, "entry_sp": number(entry_sp), "depth": number(depth)})),
        "bind_local" => session
            .bind_local(args[0].as_str().unwrap(), usize_arg(&args[1]) as i64, kwargs["internal_index"].as_i64(), frame)
            .map(|(name, stack_index, display, available)| json!({"name": name, "stack_index": number(stack_index), "display": display, "available": available})),
        "resnapshot" => session.snapshot().map(|view| stringify_ints(view_json(&view))),
        other => Err(format!("inspect '{other}' is not available on REVM yet")),
    }
}

fn run_case(case: &Value) {
    let project = load_build_info(&parity_dir().join("bank-build-info.json")).expect("load build-info");
    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project, accounts, false);
    session.armed = true;
    for request in case["setup"].as_array().unwrap() {
        session.transact(transaction(request)).unwrap();
        let SessionEvent::Finished(finished) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("setup paused") };
        assert!(finished.success);
    }
    let breakpoint = &case["breakpoint"];
    if breakpoint["op"] == "function" {
        session.break_at_function(breakpoint["name"].as_str().unwrap(), false, None).unwrap();
    } else {
        session.break_at_line(breakpoint["source"].as_str().unwrap(), breakpoint["line"].as_u64().unwrap() as usize, false, None).unwrap();
    }
    session.transact(transaction(&case["trace"])).unwrap();
    let SessionEvent::Paused(stop) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("did not stop") };
    assert_eq!(view_json(&stop), case["stop"], "stop");
    for (call_spec, expected) in case["calls"].as_array().unwrap().iter().zip(case["results"].as_array().unwrap()) {
        let ours = match call(&mut session, call_spec) {
            Ok(value) => json!({"ok": value}),
            Err(error) => json!({"error": error}),
        };
        assert_eq!(ours, *expected, "op {call_spec}");
    }
    let after = session.refresh_snapshot().unwrap().unwrap();
    assert_eq!(view_json(&after), case["after"], "snapshot after the writes");
    let finished = loop {
        match session.run(StepMode::Run, 1, None).unwrap() {
            SessionEvent::Finished(finished) => break finished,
            SessionEvent::Paused(_) => {}
        }
    };
    assert_eq!(Some(finished.success), case["success"].as_bool(), "success");
    assert_eq!(Some(finished.gas_used), case["gas_used"].as_u64(), "gas used");
}

#[test]
fn inspect_ops_match_the_python_session() {
    let path = parity_dir().join("inspect.json");
    let reference: Value = serde_json::from_slice(&std::fs::read(path).expect("read inspect.json")).unwrap();
    for case in reference["cases"].as_array().unwrap() {
        run_case(case);
    }
}
