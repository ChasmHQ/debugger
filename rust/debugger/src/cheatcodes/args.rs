//! Parsing and encoding cheat arguments typed at the prompt.
//!
//! Ported from `src/chasm_debugger/cheatcodes/args.py`. An argument is either a plain
//! literal (an integer, `1 ether`, a 0x address or bytes value, `true`/`false`, a
//! quoted string) or a Solidity expression the caller already evaluated. An evaluated
//! argument carries solc's ABI type and picks the overload directly; a literal is
//! ranked against the declared types.

use num_bigint::{BigInt, Sign};
use revm::primitives::U256;

use crate::abi::{AbiType, AbiValue};

use super::abi as strict_abi;
use super::registry::{CheatError, CheatSpec, spec_by_name, specs_by_name};
use super::util::{address_array, bigint_from_word, bytes_repr, canonical_address, fromhex, hex_lower, int_base, str_repr, word_from_bigint};

const ETHER_UNITS: [(&str, u64); 5] = [
    ("wei", 1),
    ("gwei", 1_000_000_000),
    ("szabo", 1_000_000_000_000),
    ("finney", 1_000_000_000_000_000),
    ("ether", 1_000_000_000_000_000_000),
];

/// Rank for a declared type that does not match solc's type for the argument at all.
const MISMATCH: u32 = 50;

/// One literal, in the shapes `args.py` passes around as plain Python values.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ArgValue {
    Bool(bool),
    Int(BigInt),
    Text(String),
}

impl ArgValue {
    /// Python's `repr(value)`, used in coercion error messages.
    fn repr(&self) -> String {
        match self {
            ArgValue::Bool(true) => "True".to_string(),
            ArgValue::Bool(false) => "False".to_string(),
            ArgValue::Int(value) => value.to_string(),
            ArgValue::Text(text) => str_repr(text),
        }
    }

    /// Python's `str(value)`.
    fn render(&self) -> String {
        match self {
            ArgValue::Bool(true) => "True".to_string(),
            ArgValue::Bool(false) => "False".to_string(),
            ArgValue::Int(value) => value.to_string(),
            ArgValue::Text(text) => text.clone(),
        }
    }
}

/// One argument on its way into a cheat call.
///
/// `abi_type` is set only when solc typed the argument (an evaluated Solidity
/// expression); a literal leaves it `None` and is ranked against the declared types
/// instead. `text` and `note` exist for the error message.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CheatArg {
    pub value: ArgValue,
    pub abi_type: Option<AbiType>,
    pub text: String,
    pub note: String,
}

impl CheatArg {
    pub fn plain(value: ArgValue) -> Self {
        Self { value, abi_type: None, text: String::new(), note: String::new() }
    }

    pub fn typed(value: ArgValue, abi_type: AbiType, text: impl Into<String>, note: impl Into<String>) -> Self {
        Self { value, abi_type: Some(abi_type), text: text.into(), note: note.into() }
    }

    pub fn shown(&self) -> String {
        if self.text.is_empty() { self.value.render() } else { self.text.clone() }
    }
}

/// One prompt literal, or `None` if the text is not one.
fn parse_literal(text: &str) -> Option<ArgValue> {
    let text = crate::commands::parsing::python_strip(text);
    let quoted = (text.starts_with('"') && text.ends_with('"')) || (text.starts_with('\'') && text.ends_with('\''));
    if quoted {
        let inner = if text.len() >= 2 { &text[1..text.len() - 1] } else { "" };
        return Some(ArgValue::Text(inner.to_string()));
    }
    let lowered = text.to_lowercase();
    for (unit, multiplier) in ETHER_UNITS {
        if lowered.ends_with(unit) {
            let head = crate::commands::parsing::python_strip(&lowered[..lowered.len() - unit.len()]);
            let digits = head.replace('_', "");
            if !digits.is_empty() && digits.chars().all(|character| character.is_ascii_digit()) {
                if let Ok(value) = digits.parse::<BigInt>() {
                    return Some(ArgValue::Int(value * BigInt::from(multiplier)));
                }
            }
        }
    }
    if text.starts_with("0x") || text.starts_with("0X") {
        return Some(ArgValue::Text(text.to_string()));
    }
    if lowered == "true" {
        return Some(ArgValue::Bool(true));
    }
    if lowered == "false" {
        return Some(ArgValue::Bool(false));
    }
    int_base(text, 10).ok().map(ArgValue::Int)
}

/// Parse one interactive argument: `1 ether`, an address/bytes hex, an int, or a quoted
/// string. Text that is none of those comes back unchanged.
pub fn parse_cheat_arg(text: &str) -> ArgValue {
    parse_literal(text).unwrap_or_else(|| ArgValue::Text(crate::commands::parsing::python_strip(text).to_string()))
}

/// Whether the text is a prompt literal. If it is not, it may be Solidity.
pub fn is_cheat_literal(text: &str) -> bool {
    parse_literal(text).is_some()
}

/// Zero-pad a short hex literal to 20 bytes, as Solidity's `address(0xcafe)` does.
fn as_address(text: &str) -> String {
    if text.to_lowercase().starts_with("0x") && text.len() < 42 {
        format!("0x{:0>40}", &text[2..])
    } else {
        text.to_string()
    }
}

fn coerce(abi_type: &AbiType, value: &ArgValue) -> Result<AbiValue, String> {
    match abi_type {
        AbiType::Uint(bits) | AbiType::Int(bits) => {
            let number = match value {
                ArgValue::Text(text) => {
                    int_base(text, if text.to_lowercase().starts_with("0x") { 16 } else { 10 })?
                }
                ArgValue::Int(number) => number.clone(),
                ArgValue::Bool(flag) => BigInt::from(u8::from(*flag)),
            };
            if matches!(abi_type, AbiType::Uint(_)) {
                if number.sign() == Sign::Minus || number.magnitude().bits() > *bits as u64 {
                    return Err(format!("{} is not a uint{bits}", value.repr()));
                }
                Ok(AbiValue::Uint(U256::from_be_slice(&number.magnitude().to_bytes_be())))
            } else {
                Ok(AbiValue::Int(word_from_bigint(&number), *bits))
            }
        }
        AbiType::Bool => match value {
            ArgValue::Bool(flag) => Ok(AbiValue::Bool(*flag)),
            ArgValue::Int(number) if *number == BigInt::from(0) => Ok(AbiValue::Bool(false)),
            ArgValue::Int(number) if *number == BigInt::from(1) => Ok(AbiValue::Bool(true)),
            _ => Err(format!("{} is not a bool", value.repr())),
        },
        AbiType::Address => match value {
            ArgValue::Text(text) => {
                let address = canonical_address(&as_address(text))?;
                Ok(AbiValue::Address(address_array(address)))
            }
            _ => Err(format!("{} is not an address", value.repr())),
        },
        AbiType::FixedBytes(32) => match value {
            ArgValue::Int(number) => {
                if number.sign() == Sign::Minus || number.magnitude().bits() > 256 {
                    return Err(format!("{} is not a bytes32", value.repr()));
                }
                let mut bytes = vec![0u8; 32];
                let raw = number.magnitude().to_bytes_be();
                bytes[32 - raw.len()..].copy_from_slice(&raw);
                Ok(AbiValue::FixedBytes(bytes))
            }
            ArgValue::Text(text) => {
                let digits = text.strip_prefix("0x").or_else(|| text.strip_prefix("0X")).unwrap_or(text);
                let mut bytes = fromhex(digits)?;
                if bytes.len() > 32 {
                    return Err(format!("{} is not a bytes32", value.repr()));
                }
                bytes.resize(32, 0);
                Ok(AbiValue::FixedBytes(bytes))
            }
            ArgValue::Bool(_) => Err(format!("{} is not a bytes32", value.repr())),
        },
        AbiType::Bytes => match value {
            ArgValue::Text(text) => {
                let digits = text.strip_prefix("0x").or_else(|| text.strip_prefix("0X")).unwrap_or(text);
                Ok(AbiValue::Bytes(fromhex(digits)?))
            }
            ArgValue::Int(number) => {
                let count = usize::try_from(number).map_err(|_| format!("{} is not bytes", value.repr()))?;
                Ok(AbiValue::Bytes(vec![0u8; count]))
            }
            ArgValue::Bool(_) => Ok(AbiValue::Bytes(vec![0u8])),
        },
        AbiType::String => match value {
            ArgValue::Text(text) => Ok(AbiValue::Text(text.clone())),
            _ => Err(format!("{} is not a string", value.repr())),
        },
        _ => Err(format!("{} does not fit {}", value.repr(), abi_name(abi_type))),
    }
}

fn abi_name(abi_type: &AbiType) -> String {
    match abi_type {
        AbiType::Uint(bits) => format!("uint{bits}"),
        AbiType::Int(bits) => format!("int{bits}"),
        AbiType::Bool => "bool".to_string(),
        AbiType::Address => "address".to_string(),
        AbiType::FixedBytes(size) => format!("bytes{size}"),
        AbiType::Bytes => "bytes".to_string(),
        AbiType::String => "string".to_string(),
        AbiType::Array(inner) => format!("{}[]", abi_name(inner)),
        AbiType::FixedArray(inner, length) => format!("{}[{length}]", abi_name(inner)),
        AbiType::Tuple(members) => format!("({})", members.iter().map(abi_name).collect::<Vec<_>>().join(",")),
    }
}

/// Types that differ only in width, so `uint8` still fits a `uint256` parameter.
fn abi_family(abi_type: &AbiType) -> String {
    match abi_type {
        AbiType::Array(inner) => format!("{}[]", abi_family(inner)),
        AbiType::Uint(_) => "uint".to_string(),
        AbiType::Int(_) => "int".to_string(),
        AbiType::FixedBytes(_) => "bytes32".to_string(),
        other => abi_name(other),
    }
}

/// How well a declared parameter type suits one argument; lower is better.
fn type_rank(abi_type: &AbiType, arg: &CheatArg) -> u32 {
    if let Some(typed) = &arg.abi_type {
        if abi_type == typed {
            return 0;
        }
        return if abi_family(abi_type) == abi_family(typed) { 1 } else { MISMATCH };
    }
    let name = abi_name(abi_type);
    let order: Vec<&str> = match &arg.value {
        ArgValue::Bool(_) => vec!["bool", "uint256", "int256", "bytes32", "string"],
        ArgValue::Int(number) => {
            let head = if number.sign() == Sign::Minus { "int256" } else { "uint256" };
            vec![head, "int256", "bytes32", "bool", "string"]
        }
        ArgValue::Text(text) if text.to_lowercase().starts_with("0x") => {
            if text.len() == 42 {
                vec!["address", "bytes32", "bytes", "uint256", "string"]
            } else {
                vec!["bytes32", "bytes", "uint256", "address", "string"]
            }
        }
        ArgValue::Text(_) => vec!["string", "bytes"],
    };
    match order.iter().position(|candidate| *candidate == name.as_str()) {
        Some(index) => index as u32,
        None => order.len() as u32,
    }
}

/// Why one overload turned an argument down, kept for the error message.
struct Rejection {
    spec: &'static CheatSpec,
    index: usize,
    arg: CheatArg,
    abi_type: String,
}

fn coerce_all(spec: &'static CheatSpec, args: &[CheatArg]) -> Result<Vec<AbiValue>, (usize, String)> {
    let mut coerced = Vec::with_capacity(args.len());
    for (index, (abi_type, arg)) in spec.arg_types.iter().zip(args).enumerate() {
        match coerce(abi_type, &arg.value) {
            Ok(value) => coerced.push(value),
            Err(_) => return Err((index, abi_name(abi_type))),
        }
    }
    Ok(coerced)
}

fn overload_error(name: &str, rejections: &[Rejection]) -> CheatError {
    let best = &rejections[0];
    let mut message = format!("vm.{name}: argument {} ({}) is not a valid {}", best.index + 1, best.arg.shown(), best.abi_type);
    if !best.arg.note.is_empty() {
        message.push_str(&format!(" ({})", best.arg.note));
    }
    if rejections.len() > 1 {
        message.push_str(&format!("; closest of {} overloads is vm.{}", rejections.len(), best.spec.signature));
    }
    CheatError::new(message)
}

fn select_overload(name: &str, args: &[CheatArg]) -> Result<(&'static CheatSpec, Vec<AbiValue>), CheatError> {
    let candidates = specs_by_name(name);
    if candidates.is_empty() {
        return Err(CheatError::new(format!("unknown or unimplemented cheatcode: vm.{name}")));
    }
    let mut fitting: Vec<&'static CheatSpec> = candidates.into_iter().filter(|spec| spec.arg_types.len() == args.len()).collect();
    if fitting.is_empty() {
        let mut arities: Vec<usize> = specs_by_name(name).iter().map(|spec| spec.arg_types.len()).collect();
        arities.sort_unstable();
        arities.dedup();
        let listed = arities.iter().map(usize::to_string).collect::<Vec<_>>().join(" or ");
        return Err(CheatError::new(format!("vm.{name} takes {listed} argument(s), got {}", args.len())));
    }
    fitting.sort_by_key(|spec| {
        let rank: u32 = spec.arg_types.iter().zip(args).map(|(abi_type, arg)| type_rank(abi_type, arg)).sum();
        (rank, spec.signature.clone())
    });
    let mut rejections: Vec<Rejection> = Vec::new();
    for spec in fitting {
        let outcome = match coerce_all(spec, args) {
            Ok(coerced) => match crate::abi::encode(&spec.arg_types, &coerced) {
                Ok(_) => Ok(coerced),
                Err(_) => Err((0usize, abi_name(&spec.arg_types[0]))),
            },
            Err(failure) => Err(failure),
        };
        match outcome {
            Ok(coerced) => return Ok((spec, coerced)),
            Err((index, abi_type)) => rejections.push(Rejection { spec, index, arg: args[index].clone(), abi_type }),
        }
    }
    Err(overload_error(name, &rejections))
}

/// Build the calldata (selector + ABI args) for an interactive `vm.<name>(...)`.
pub fn encode_cheat_call(name: &str, values: &[CheatArg]) -> Result<Vec<u8>, CheatError> {
    let (spec, coerced) = select_overload(name, values)?;
    let mut calldata = super::registry::selector(&spec.signature).to_vec();
    if !spec.arg_types.is_empty() {
        let encoded = crate::abi::encode(&spec.arg_types, &coerced).map_err(|message| CheatError::classed("ValueOutOfBounds", message))?;
        calldata.extend_from_slice(&encoded);
    }
    Ok(calldata)
}

/// Render a cheat's return value (load/addr/sign) for the prompt.
pub fn format_cheat_result(name: &str, output: &[u8]) -> Result<String, CheatError> {
    let Some(spec) = spec_by_name(name, None) else {
        return Ok("ok".to_string());
    };
    if spec.ret_types.is_empty() {
        return Ok("ok".to_string());
    }
    let values = strict_abi::decode(&spec.ret_types, output)?;
    Ok(values.iter().map(py_str).collect::<Vec<_>>().join(", "))
}

/// Python's `str(value)` for one decoded ABI value.
///
/// `format_cheat_result` renders a top-level bytes value with `.hex()` but a list with
/// `str()`, which prints a tuple and each `bytes` inside it as a `b'...'` repr.
fn py_str(value: &AbiValue) -> String {
    render_value(value, false)
}

fn render_value(value: &AbiValue, nested: bool) -> String {
    match value {
        AbiValue::Uint(word) => word.to_string(),
        AbiValue::Int(word, bits) => bigint_from_word(*word, *bits).to_string(),
        AbiValue::Bool(true) => "True".to_string(),
        AbiValue::Bool(false) => "False".to_string(),
        AbiValue::Address(bytes) => {
            // eth_abi hands Python a hex string, so a nested address is repr'd with quotes.
            let text = format!("0x{}", hex_lower(bytes));
            if nested { str_repr(&text) } else { text }
        }
        AbiValue::FixedBytes(bytes) | AbiValue::Bytes(bytes) => {
            if nested { bytes_repr(bytes) } else { hex_lower(bytes) }
        }
        AbiValue::Text(text) => {
            if nested { str_repr(text) } else { text.clone() }
        }
        AbiValue::Array(items) | AbiValue::Tuple(items) => {
            let rendered: Vec<String> = items.iter().map(|item| render_value(item, true)).collect();
            // Python prints a one-element tuple with a trailing comma.
            if rendered.len() == 1 { format!("({},)", rendered[0]) } else { format!("({})", rendered.join(", ")) }
        }
    }
}

