//! Differential replay of the terminal UI's geometry and pane text against the
//! reference recorded from the Python/Textual frontend.
//!
//! `tests/parity/gen_tui_reference.py` runs a headless Textual app over the real pane
//! classes and stores every resolved region, every pane's plain text and every styled
//! span (start, end, attributes). This test reconstructs the synthetic frame for each
//! case, renders with the Rust port and compares both halves exactly.

use std::collections::{BTreeMap, BTreeSet};

use chasm_debugger::ui::layout::{
    hex_compact, is_zero, local_stack_labels, memory_region, pending_storage_slot, resolve_layout,
    BacktraceRow, DisassemblyRow, FrameView, FunctionView, LayoutSpec, LocalView, PaneId, Rect,
    StackEntry, StorageRow, TextContent,
};
use chasm_debugger::ui::panes::{
    render_call_stack, render_disassembly, render_log, render_memory, render_source,
    render_stack_values, render_status, render_storage, render_variables,
};
use chasm_debugger::ui::theme::{Color, Style};
use revm::primitives::U256;
use serde_json::{json, Map, Value};

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/parity/reference/tui.json");
    serde_json::from_slice(
        &std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display())),
    )
    .expect("parse tui.json")
}

fn cases(pane: &str) -> Vec<Value> {
    reference()["panes"]
        .as_array()
        .expect("panes array")
        .iter()
        .filter(|case| case["pane"] == pane)
        .cloned()
        .collect()
}

fn color_json(color: Color) -> Value {
    match color {
        Color::Ansi(index) => json!(format!("ansi:{index}")),
        Color::Rgb(red, green, blue) => json!(format!("#{red:02x}{green:02x}{blue:02x}")),
    }
}

fn style_json(style: &Style) -> Value {
    let mut map = Map::new();
    for (name, enabled) in [
        ("bold", style.bold),
        ("dim", style.dim),
        ("italic", style.italic),
        ("underline", style.underline),
        ("reverse", style.reverse),
    ] {
        if enabled {
            map.insert(name.to_string(), json!(true));
        }
    }
    if let Some(foreground) = style.fg {
        map.insert("fg".to_string(), color_json(foreground));
    }
    if let Some(background) = style.bg {
        map.insert("bg".to_string(), color_json(background));
    }
    Value::Object(map)
}

fn assert_content(name: &str, content: &TextContent, expected: &Value) {
    let plain = expected["plain"].as_str().expect("plain string");
    assert_eq!(
        content.plain(),
        plain,
        "{name}: plain text differs\nours: {:?}\npython: {:?}",
        content.plain(),
        plain
    );
    let spans = expected["spans"].as_array().expect("spans array");
    assert_eq!(
        content.spans().len(),
        spans.len(),
        "{name}: span count differs (ours {}, python {})\nours: {:?}",
        content.spans().len(),
        spans.len(),
        content.spans()
    );
    for (index, (span, expected)) in content.spans().iter().zip(spans).enumerate() {
        assert_eq!(
            span.start,
            expected["start"].as_u64().expect("span start") as usize,
            "{name}: span {index} start"
        );
        assert_eq!(
            span.end,
            expected["end"].as_u64().expect("span end") as usize,
            "{name}: span {index} end (style {:?})",
            style_json(&span.style)
        );
        assert_eq!(
            style_json(&span.style),
            expected["style"],
            "{name}: span {index} ({}..{}) style",
            span.start,
            span.end
        );
    }
}

fn as_usize(value: &Value) -> usize {
    value.as_u64().expect("non-negative integer") as usize
}

fn opt_string(value: &Value) -> Option<String> {
    value.as_str().map(str::to_string)
}

/// Parse a decimal or 0x-prefixed hexadecimal integer into a 256-bit word.
fn parse_u256(value: &Value) -> U256 {
    match value {
        Value::String(text) => parse_u256_text(text),
        Value::Number(number) => parse_u256_text(&number.to_string()),
        other => panic!("expected integer, found {other}"),
    }
}

fn parse_u256_text(text: &str) -> U256 {
    let (radix, digits) = match text.strip_prefix("0x").or_else(|| text.strip_prefix("0X")) {
        Some(digits) => (16u8, digits),
        None => (10u8, text),
    };
    let mut value = U256::ZERO;
    for ch in digits.chars() {
        let digit = ch.to_digit(radix as u32).unwrap_or_else(|| panic!("bad digit {ch:?} in {text:?}"));
        value = value * U256::from(radix) + U256::from(digit);
    }
    value
}

fn hex_decode(text: &str) -> Vec<u8> {
    assert!(text.len() % 2 == 0, "odd hex string");
    (0..text.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap())
        .collect()
}

fn frame(value: &Value) -> Option<FrameView> {
    if value.is_null() {
        return None;
    }
    let function = &value["function"];
    Some(FrameView {
        mnemonic: value["mnemonic"].as_str().unwrap().to_string(),
        stack: value["stack"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| StackEntry {
                index: as_usize(&entry["index"]),
                value: parse_u256(&entry["value"]),
            })
            .collect(),
        memory: hex_decode(value["memory"].as_str().unwrap()),
        memory_size: as_usize(&value["memory_size"]),
        source_key: opt_string(&value["source_key"]),
        line: as_usize(&value["line"]),
        contract_name: opt_string(&value["contract_name"]),
        function: if function.is_null() {
            None
        } else {
            Some(FunctionView {
                contract: function["contract"].as_str().unwrap().to_string(),
                name: function["name"].as_str().unwrap().to_string(),
                kind: function["kind"].as_str().unwrap().to_string(),
                parameters: function["parameters"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|parameter| parameter.as_str().unwrap().to_string())
                    .collect(),
            })
        },
        backtrace: value["backtrace"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| BacktraceRow {
                index: entry["index"].as_i64().unwrap(),
                name: entry["name"].as_str().unwrap().to_string(),
                line: as_usize(&entry["line"]),
                pc: entry["pc"].as_u64().unwrap(),
                kind: entry["kind"].as_str().unwrap().to_string(),
                detail: entry["detail"].as_str().unwrap().to_string(),
                source_key: opt_string(&entry["source_key"]),
            })
            .collect(),
        locals: value["locals"]
            .as_array()
            .unwrap()
            .iter()
            .map(|local| LocalView {
                name: local["name"].as_str().unwrap().to_string(),
                kind: local["kind"].as_str().unwrap().to_string(),
                available: local["available"].as_bool().unwrap(),
                position: if local["position"].is_null() {
                    None
                } else {
                    Some(as_usize(&local["position"]))
                },
                words: as_usize(&local["words"]),
            })
            .collect(),
        static_gas: value["static_gas"].as_u64(),
        gas_remaining: value["gas_remaining"].as_u64().unwrap(),
        gas_limit: value["gas_limit"].as_u64().unwrap(),
        depth: value["depth"].as_u64().unwrap(),
        pc: value["pc"].as_u64().unwrap(),
        is_static: value["is_static"].as_bool().unwrap(),
        stop_reason: value["stop_reason"].as_str().unwrap().to_string(),
        annotation: value["annotation"].as_str().unwrap().to_string(),
    })
}

fn tuples3(value: &Value) -> Vec<(String, String, String)> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|row| {
            let row = row.as_array().unwrap();
            (
                row[0].as_str().unwrap().to_string(),
                row[1].as_str().unwrap().to_string(),
                row[2].as_str().unwrap().to_string(),
            )
        })
        .collect()
}

fn storage_rows(value: &Value) -> Vec<StorageRow> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|row| {
            let row = row.as_array().unwrap();
            StorageRow {
                slot: parse_u256(&row[0]),
                offset: row[1].as_i64().unwrap() as i128,
                name: row[2].as_str().unwrap().to_string(),
                value: row[4].as_str().unwrap().to_string(),
            }
        })
        .collect()
}

fn disassembly_rows(value: &Value) -> Vec<DisassemblyRow> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|row| DisassemblyRow {
            pc: row["pc"].as_u64().unwrap(),
            text: row["text"].as_str().unwrap().to_string(),
            current: row["current"].as_bool().unwrap(),
            jumpdest: row["jumpdest"].as_bool().unwrap(),
        })
        .collect()
}

// ==================================================================
// geometry
// ==================================================================

#[test]
fn layout_spec_matches_reference() {
    let expected = &reference()["layout_spec"];
    let spec = LayoutSpec::default();
    assert_eq!(spec.status_height, expected["status_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.log_height_percent, expected["log_height_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.log_min_height, expected["log_min_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.prompt_height, expected["prompt_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.left_width_percent, expected["left_width_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.right_width_percent, expected["right_width_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.source_min_height, expected["source_min_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.lowlevel_height_percent, expected["lowlevel_height_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.lowlevel_min_height, expected["lowlevel_min_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.disasm_width_percent, expected["disasm_width_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.stack_width_percent, expected["stack_width_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.memory_width_percent, expected["memory_width_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.callstack_height_percent, expected["callstack_height_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.callstack_min_height, expected["callstack_min_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.variables_height_percent, expected["variables_height_percent"].as_u64().unwrap() as u32);
    assert_eq!(spec.variables_min_height, expected["variables_min_height"].as_u64().unwrap() as u32);
    assert_eq!(spec.storage_min_height, expected["storage_min_height"].as_u64().unwrap() as u32);
}

fn rect_array(rect: Rect) -> Value {
    json!([rect.x, rect.y, rect.width, rect.height])
}

#[test]
fn regions_match_textual() {
    let spec = LayoutSpec::default();
    let region_cases = reference()["regions"].as_array().unwrap().clone();
    assert!(!region_cases.is_empty());
    for case in region_cases {
        let width = case["width"].as_u64().unwrap() as u32;
        let height = case["height"].as_u64().unwrap() as u32;
        let regions = resolve_layout(&spec, width, height);
        let expected = &case["rects"];
        let ours = [
            ("status", rect_array(regions.status)),
            ("main", rect_array(regions.main)),
            ("left", rect_array(regions.left)),
            ("source", rect_array(regions.source)),
            ("lowlevel", rect_array(regions.lowlevel)),
            ("disasm", rect_array(regions.disasm)),
            ("stack", rect_array(regions.stack)),
            ("memory", rect_array(regions.memory)),
            ("right", rect_array(regions.right)),
            ("callstack", rect_array(regions.callstack)),
            ("variables", rect_array(regions.variables)),
            ("storage", rect_array(regions.storage)),
            ("log", rect_array(regions.log)),
            ("prompt", rect_array(regions.prompt)),
        ];
        for (name, rect) in ours {
            assert_eq!(rect, expected[name], "{width}x{height}: {name} region");
        }
        let expected_widths = &case["inner_widths"];
        for (name, pane) in [
            ("source", PaneId::Source),
            ("disasm", PaneId::Disasm),
            ("stack", PaneId::Stack),
            ("memory", PaneId::Memory),
            ("callstack", PaneId::Callstack),
            ("variables", PaneId::Variables),
            ("storage", PaneId::Storage),
            ("log", PaneId::Log),
        ] {
            assert_eq!(
                regions.inner_width(pane),
                as_usize(&expected_widths[name]),
                "{width}x{height}: {name} inner width"
            );
        }
    }
}

// ==================================================================
// pure helpers
// ==================================================================

#[test]
fn helpers_match_python() {
    let helpers = &reference()["helpers"];

    for case in helpers["memory_region"].as_array().unwrap() {
        assert_eq!(
            memory_region(as_usize(&case["offset"])),
            case["region"].as_str().unwrap(),
            "memory_region({})",
            as_usize(&case["offset"])
        );
    }

    for case in helpers["hex_compact"].as_array().unwrap() {
        let value = parse_u256(&case["value"]);
        let budget = as_usize(&case["budget"]);
        assert_eq!(
            hex_compact(value, budget),
            case["text"].as_str().unwrap(),
            "hex_compact({}, {budget})",
            case["value"].as_str().unwrap()
        );
    }

    for case in helpers["is_zero"].as_array().unwrap() {
        assert_eq!(
            is_zero(case["word"].as_str().unwrap()),
            case["zero"].as_bool().unwrap(),
            "is_zero({:?})",
            case["word"].as_str().unwrap()
        );
    }

    for case in helpers["pending_storage_slot"].as_array().unwrap() {
        let frame = frame(&case["frame"]);
        let ours = frame.as_ref().and_then(pending_storage_slot);
        let expected = if case["slot"].is_null() {
            None
        } else {
            Some(parse_u256(&case["slot"]))
        };
        assert_eq!(ours, expected, "pending_storage_slot({})", case["name"]);
    }

    for case in helpers["local_stack_labels"].as_array().unwrap() {
        let frame = frame(&case["frame"]);
        let ours: BTreeMap<usize, (String, String)> = frame
            .as_ref()
            .map(|frame| {
                local_stack_labels(frame)
                    .into_iter()
                    .enumerate()
                    .filter_map(|(index, label)| label.map(|label| (index, label)))
                    .collect()
            })
            .unwrap_or_default();
        let expected: BTreeMap<usize, (String, String)> = case["labels"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(index, label)| {
                let label = label.as_array().unwrap();
                (
                    index.parse().unwrap(),
                    (
                        label[0].as_str().unwrap().to_string(),
                        label[1].as_str().unwrap().to_string(),
                    ),
                )
            })
            .collect();
        assert_eq!(ours, expected, "local_stack_labels({})", case["name"]);
    }
}

// ==================================================================
// panes
// ==================================================================

#[test]
fn source_cases_match_python() {
    let cases = cases("source");
    assert!(!cases.is_empty());
    for case in &cases {
        let input = &case["input"];
        let frame = frame(&input["frame"]);
        let source_text = opt_string(&input["source_text"]);
        let breakpoints: BTreeSet<usize> = input["breakpoints"]
            .as_array()
            .unwrap()
            .iter()
            .map(as_usize)
            .collect();
        let gas: BTreeMap<usize, u64> = input["gas_by_line"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(line, spent)| (line.parse().unwrap(), spent.as_u64().unwrap()))
            .collect();
        let content = render_source(
            frame.as_ref(),
            source_text.as_deref(),
            &breakpoints,
            &gas,
            as_usize(&case["inner_width"]),
        );
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn call_stack_cases_match_python() {
    let cases = cases("call_stack");
    assert!(!cases.is_empty());
    for case in &cases {
        let input = &case["input"];
        let frame = frame(&input["frame"]);
        let content = render_call_stack(
            frame.as_ref(),
            input["selected"].as_i64().unwrap(),
            as_usize(&case["inner_width"]),
        );
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn variables_cases_match_python() {
    let cases = cases("variables");
    assert!(!cases.is_empty());
    for case in &cases {
        let input = &case["input"];
        let frame = frame(&input["frame"]);
        let state_vars = tuples3(&input["state_vars"]);
        let args = tuples3(&input["args"]);
        let displays: Vec<(String, String)> = input["displays"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| {
                (
                    row[0].as_str().unwrap().to_string(),
                    row[1].as_str().unwrap().to_string(),
                )
            })
            .collect();
        let locals = tuples3(&input["locals"]);
        let content = render_variables(
            frame.as_ref(),
            &state_vars,
            &args,
            &displays,
            &locals,
            as_usize(&case["inner_width"]),
        );
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn storage_cases_match_python() {
    let cases = cases("storage");
    assert!(!cases.is_empty());
    for case in &cases {
        let input = &case["input"];
        let frame = frame(&input["frame"]);
        let rows = storage_rows(&input["rows"]);
        let pending = if input["pending_slot"].is_null() {
            None
        } else {
            Some(parse_u256(&input["pending_slot"]))
        };
        let content = render_storage(
            frame.as_ref(),
            &rows,
            pending,
            as_usize(&case["inner_width"]),
        );
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn disassembly_cases_match_python() {
    let cases = cases("disassembly");
    assert!(!cases.is_empty());
    for case in &cases {
        let input = &case["input"];
        let frame = frame(&input["frame"]);
        let rows = disassembly_rows(&input["rows"]);
        let content = render_disassembly(&rows, frame.as_ref(), as_usize(&case["inner_width"]));
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn stack_cases_match_python() {
    let cases = cases("stack");
    assert!(!cases.is_empty());
    for case in &cases {
        let input = &case["input"];
        let frame = frame(&input["frame"]);
        let content = render_stack_values(
            frame.as_ref(),
            as_usize(&input["limit"]),
            as_usize(&case["inner_width"]),
        );
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn memory_cases_match_python() {
    let cases = cases("memory");
    assert!(!cases.is_empty());
    for case in &cases {
        let frame = frame(&case["input"]["frame"]);
        let content = render_memory(frame.as_ref(), as_usize(&case["inner_width"]));
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn status_cases_match_python() {
    let cases = cases("status");
    assert!(!cases.is_empty());
    for case in &cases {
        let frame = frame(&case["input"]["frame"]);
        let content = render_status(frame.as_ref(), case["input"]["running"].as_bool().unwrap());
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}

#[test]
fn log_cases_match_python() {
    let cases = cases("log");
    assert!(!cases.is_empty());
    for case in &cases {
        let writes: Vec<&str> = case["input"]["writes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|write| write.as_str().unwrap())
            .collect();
        let content = render_log(&writes);
        assert_content(case["name"].as_str().unwrap(), &content, case);
    }
}
