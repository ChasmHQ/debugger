//! Revert data decoding, ported from `decode_revert` in
//! `src/chasm_debugger/decode.py`.
//!
//! Custom errors are matched against the artifact ABI by selector; anything else falls
//! back to the first 64 bytes of raw output, as the Python frontend prints it.

use revm::primitives::{U256, keccak256};
use serde_json::Value;

fn panic_reason(code: U256) -> &'static str {
    match u64::try_from(code) {
        Ok(0x00) => "generic compiler panic",
        Ok(0x01) => "assert(false)",
        Ok(0x11) => "arithmetic overflow or underflow",
        Ok(0x12) => "division or modulo by zero",
        Ok(0x21) => "invalid enum conversion",
        Ok(0x22) => "invalid storage byte array encoding",
        Ok(0x31) => "pop() on an empty array",
        Ok(0x32) => "array index out of bounds",
        Ok(0x41) => "out of memory",
        Ok(0x51) => "call to an uninitialised internal function",
        _ => "unknown panic",
    }
}

fn word(data: &[u8], index: usize) -> Option<U256> {
    let start = index.checked_mul(32)?;
    data.get(start..start + 32).map(U256::from_be_slice)
}

/// ABI-decode a single `string` from a payload (head word is the offset).
fn decode_string(payload: &[u8]) -> Option<String> {
    let offset = usize::try_from(word(payload, 0)?).ok()?;
    let length = usize::try_from(U256::from_be_slice(payload.get(offset..offset.checked_add(32)?)?)).ok()?;
    let start = offset.checked_add(32)?;
    let bytes = payload.get(start..start.checked_add(length)?)?;
    String::from_utf8(bytes.to_vec()).ok()
}

/// Python's `f"{code:02x}"`: lower-case hex, at least two digits.
fn hex2(code: U256) -> String {
    let text = format!("{code:x}");
    if text.len() < 2 { format!("0{text}") } else { text }
}

fn error_selector(entry: &Value) -> Option<[u8; 4]> {
    let name = entry.get("name")?.as_str()?;
    let inputs = entry.get("inputs").and_then(Value::as_array).cloned().unwrap_or_default();
    let types: Vec<String> = inputs.iter().map(canonical_type).collect::<Option<Vec<_>>>()?;
    let signature = format!("{name}({})", types.join(","));
    let hash = keccak256(signature.as_bytes());
    let mut selector = [0u8; 4];
    selector.copy_from_slice(&hash.0[..4]);
    Some(selector)
}

fn canonical_type(input: &Value) -> Option<String> {
    let kind = input.get("type")?.as_str()?;
    if let Some(suffix) = kind.strip_prefix("tuple") {
        let components = input.get("components")?.as_array()?;
        let inner: Vec<String> = components.iter().map(canonical_type).collect::<Option<Vec<_>>>()?;
        return Some(format!("({}){suffix}", inner.join(",")));
    }
    Some(kind.to_string())
}

/// Decode static-word arguments of a custom error the way Python's `str()` prints them.
/// Dynamic or unsupported argument types return `None`, which falls through to the next
/// ABI entry exactly as a Python decode failure does.
fn decode_static_args(entry: &Value, payload: &[u8]) -> Option<String> {
    let inputs = entry.get("inputs").and_then(Value::as_array).cloned().unwrap_or_default();
    let mut values = Vec::new();
    for (index, input) in inputs.iter().enumerate() {
        let kind = input.get("type")?.as_str()?;
        let value = word(payload, index)?;
        let rendered = if kind == "bool" {
            match u8::try_from(value) {
                Ok(0) => "False".to_string(),
                Ok(1) => "True".to_string(),
                _ => return None,
            }
        } else if kind == "address" {
            let bytes = value.to_be_bytes::<32>();
            if bytes[..12].iter().any(|byte| *byte != 0) {
                return None;
            }
            checksum_address(&bytes[12..])
        } else if let Some(width) = kind.strip_prefix("uint") {
            let bits: usize = if width.is_empty() { 256 } else { width.parse().ok()? };
            if bits < 256 && value >> bits != U256::ZERO {
                return None;
            }
            value.to_string()
        } else if let Some(width) = kind.strip_prefix("int") {
            let bits: usize = if width.is_empty() { 256 } else { width.parse().ok()? };
            signed_to_string(value, bits)?
        } else if let Some(width) = kind.strip_prefix("bytes") {
            let size: usize = width.parse().ok()?;
            if !(1..=32).contains(&size) {
                return None;
            }
            let bytes = value.to_be_bytes::<32>();
            if bytes[size..].iter().any(|byte| *byte != 0) {
                return None;
            }
            python_bytes_repr(&bytes[..size])
        } else {
            return None;
        };
        values.push(rendered);
    }
    Some(values.join(", "))
}

fn signed_to_string(value: U256, bits: usize) -> Option<String> {
    let negative = value.bit(255);
    if !negative {
        if bits < 256 && value >> (bits - 1) != U256::ZERO {
            return None;
        }
        return Some(value.to_string());
    }
    let magnitude = (!value).wrapping_add(U256::from(1u8));
    if bits < 256 && magnitude > (U256::from(1u8) << (bits - 1)) {
        return None;
    }
    Some(format!("-{magnitude}"))
}

fn checksum_address(bytes: &[u8]) -> String {
    let lower = crate::artifact::hex_lower(bytes);
    let hash = keccak256(lower.as_bytes());
    let mut out = String::from("0x");
    for (index, character) in lower.chars().enumerate() {
        let nibble = (hash.0[index / 2] >> (if index % 2 == 0 { 4 } else { 0 })) & 0x0f;
        if character.is_ascii_alphabetic() && nibble >= 8 {
            out.push(character.to_ascii_uppercase());
        } else {
            out.push(character);
        }
    }
    out
}

/// Python's `repr(bytes)`: `b'...'` with printable ASCII kept and the rest `\xNN`.
fn python_bytes_repr(bytes: &[u8]) -> String {
    let quote = if bytes.contains(&b'\'') && !bytes.contains(&b'"') { '"' } else { '\'' };
    let mut out = format!("b{quote}");
    for byte in bytes {
        match *byte {
            b'\\' => out.push_str("\\\\"),
            b'\t' => out.push_str("\\t"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            byte if byte == quote as u8 => {
                out.push('\\');
                out.push(byte as char);
            }
            0x20..=0x7e => out.push(*byte as char),
            byte => out.push_str(&format!("\\x{byte:02x}")),
        }
    }
    out.push(quote);
    out
}

/// Turn revert output into something a human can act on.
pub fn decode_revert(output: &[u8], abi: Option<&[Value]>) -> String {
    if output.is_empty() {
        return "reverted without a reason".to_string();
    }
    let selector = &output[..output.len().min(4)];
    let payload = output.get(4..).unwrap_or(&[]);
    if selector == [0x08, 0xc3, 0x79, 0xa0] {
        return match decode_string(payload) {
            Some(reason) => format!("reverted: \"{reason}\""),
            None => "reverted: <undecodable Error(string)>".to_string(),
        };
    }
    if selector == [0x4e, 0x48, 0x7b, 0x71] {
        return match word(payload, 0) {
            Some(code) => format!("panic 0x{}: {}", hex2(code), panic_reason(code)),
            None => "reverted: <undecodable Panic>".to_string(),
        };
    }
    if let Some(abi) = abi.filter(|abi| !abi.is_empty()) {
        for entry in abi {
            if entry.get("type").and_then(Value::as_str) != Some("error") {
                continue;
            }
            let Some(entry_selector) = error_selector(entry) else { continue };
            if entry_selector.as_slice() != selector {
                continue;
            }
            if let Some(args) = decode_static_args(entry, payload) {
                let name = entry.get("name").and_then(Value::as_str).unwrap_or_default();
                return format!("reverted: {name}({args})");
            }
        }
    }
    format!("reverted: 0x{}", crate::artifact::hex_lower(&output[..output.len().min(64)]))
}
