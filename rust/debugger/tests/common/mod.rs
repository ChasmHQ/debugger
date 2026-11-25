//! Helpers shared by the live-session parity tests.
#![allow(dead_code)]

use revm::primitives::{Address, U256};
use serde_json::{Value, json};

pub fn hex_decode(text: &str) -> Vec<u8> {
    let text = text.strip_prefix("0x").unwrap_or(text);
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

pub fn hex_lower(bytes: &[u8]) -> String {
    chasm_debugger::artifact::hex_lower(bytes)
}

pub fn address(text: &str) -> Address {
    let bytes = hex_decode(text);
    Address::from_slice(&bytes)
}

pub fn function_json(function: Option<&chasm_debugger::frames::FunctionInfo>) -> Value {
    match function {
        None => Value::Null,
        Some(function) => json!({
            "name": function.name,
            "kind": function.kind,
            "contract": function.contract,
            "display_name": function.display_name(),
            "signature": function.signature(),
            "ast_id": function.ast_id,
        }),
    }
}

pub fn locals_json(locals: &[chasm_debugger::locals::values::LocalValue]) -> Value {
    Value::Array(
        locals
            .iter()
            .map(|value| {
                json!({
                    "name": value.name,
                    "type_label": value.type_label,
                    "display": value.display,
                    "available": value.available,
                    "reason": value.reason,
                    "kind": value.kind,
                    "abi_type": value.abi_type,
                    "position": value.position,
                    "writable": value.writable,
                    "bindable": value.bindable(),
                })
            })
            .collect(),
    )
}

pub fn backtrace_json(rows: &[chasm_debugger::session::frames::BacktraceRow]) -> Value {
    Value::Array(
        rows.iter()
            .map(|row| {
                json!({
                    "index": row.index,
                    "name": row.name,
                    "line": row.line,
                    "pc": row.pc,
                    "kind": row.kind,
                    "detail": row.detail,
                    "address": hex_lower(row.address.as_slice()),
                    "evm_index": row.evm_index,
                    "internal_index": row.internal_index,
                    "source_key": row.source_key,
                    "render": row.render(),
                })
            })
            .collect(),
    )
}

pub fn view_json(view: &chasm_debugger::session::evm::SnapshotView) -> Value {
    json!({
        "step": view.step,
        "pc": view.pc,
        "opcode": view.opcode,
        "mnemonic": view.mnemonic,
        "depth": view.depth,
        "gas_remaining": view.gas_remaining,
        "gas_used": view.gas_used,
        "gas_limit": view.gas_limit,
        "gas_refund": view.gas_refund,
        "address": hex_lower(view.address.as_slice()),
        "code_address": hex_lower(view.code_address.as_slice()),
        "sender": hex_lower(view.sender.as_slice()),
        "value": view.value.to_string(),
        "calldata": hex_lower(&view.calldata),
        "is_static": view.is_static,
        "stack": view.stack.iter().map(U256::to_string).collect::<Vec<_>>(),
        "memory_size": view.memory_size,
        "memory": hex_lower(&view.memory),
        "contract_name": view.contract_name,
        "source_key": view.source_key,
        "file_id": view.file_id,
        "line": view.line,
        "col": view.col,
        "end_line": view.end_line,
        "jump": view.jump,
        "function": function_json(view.function.as_ref()),
        "backtrace": backtrace_json(&view.backtrace),
        "locals": locals_json(&view.locals),
        "stop_reason": view.stop_reason,
        "annotation": view.annotation,
        "hit_breakpoints": view.hit_breakpoints,
    })
}

pub fn short(value: &Value) -> String {
    let text = value.to_string();
    if text.len() > 900 { format!("{}…", &text[..900]) } else { text }
}

pub fn decimal(value: &Value) -> U256 {
    U256::from_str_radix(value.as_str().unwrap(), 10).unwrap()
}

