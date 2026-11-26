//! Differential replay of the fullscreen Textual app shell against the Rust port.
//!
//! `tests/parity/gen_tui_app_reference.py` drives the real `ChasmApp` through scripted
//! keys, mouse events and resizes, recording every step's composited screen (characters
//! plus per-cell foreground/background/attributes) and the focus/scroll/prompt state.
//! This test replays the same actions against `chasm_debugger::ui::app::App` with a fake
//! executor fed the recorded command results, renders into a Ratatui `TestBackend`, and
//! compares cell by cell.
//!
//! One region is recorded as not yet ported: the command palette's own overlay
//! (`super+p`) is a Textual modal screen whose OptionList/list styling is out of scope
//! this pass. The steps that open it carry `unsupported_regions`; cells inside those
//! rects are allowed to differ (and must differ, so the exclusion is not a free pass),
//! while every other cell and all state still have to match exactly.

use std::collections::{BTreeMap, VecDeque};
use std::path::Path;

use chasm_debugger::ui::app::{
    render, App, BreakpointView, CommandExecutor, CommandResult, Effect, GatheredPaneData,
    InitialEvent, KeyCode, KeyEvent, PaneSpec, Selection,
};
use chasm_debugger::ui::layout::{
    BacktraceRow, DisassemblyRow, FrameView, FunctionView, LocalView, PaneId, StackEntry,
    StorageRow,
};
use ratatui::Terminal;
use ratatui::backend::TestBackend;
use ratatui::buffer::Buffer;
use ratatui::style::Color as RatatuiColor;
use revm::primitives::U256;
use serde_json::Value;

// ==================================================================
// reference
// ==================================================================

fn reference() -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/tui_app.json");
    serde_json::from_slice(
        &std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display())),
    )
    .expect("parse tui_app.json")
}

fn cases() -> Vec<Value> {
    reference()["cases"].as_array().expect("cases").clone()
}

// ==================================================================
// shapes
// ==================================================================

fn parse_u256(value: &Value) -> U256 {
    let text = match value {
        Value::String(text) => text.clone(),
        Value::Number(number) => number.to_string(),
        other => panic!("expected integer, found {other}"),
    };
    let (radix, digits) = match text.strip_prefix("0x").or_else(|| text.strip_prefix("0X")) {
        Some(digits) => (16u32, digits),
        None => (10u32, text.as_str()),
    };
    let mut out = U256::ZERO;
    for ch in digits.chars() {
        let digit = ch.to_digit(radix).unwrap_or_else(|| panic!("bad digit {ch:?}"));
        out = out * U256::from(radix) + U256::from(digit);
    }
    out
}

fn hex_decode(text: &str) -> Vec<u8> {
    assert!(text.len() % 2 == 0, "odd hex length");
    (0..text.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap())
        .collect()
}

fn frame_from_json(value: &Value) -> Option<FrameView> {
    if value.is_null() {
        return None;
    }
    let function = if value["function"].is_null() {
        None
    } else {
        Some(FunctionView {
            contract: value["function"]["contract"].as_str().unwrap_or("").to_string(),
            name: value["function"]["name"].as_str().unwrap_or("").to_string(),
            kind: value["function"]["kind"].as_str().unwrap_or("").to_string(),
            parameters: value["function"]["parameters"]
                .as_array()
                .map(|rows| {
                    rows.iter()
                        .map(|row| row.as_str().unwrap_or("").to_string())
                        .collect()
                })
                .unwrap_or_default(),
        })
    };
    Some(FrameView {
        mnemonic: value["mnemonic"].as_str().unwrap_or("").to_string(),
        stack: value["stack"]
            .as_array()
            .map(|rows| {
                rows.iter()
                    .map(|row| StackEntry {
                        index: row["index"].as_u64().unwrap_or(0) as usize,
                        value: parse_u256(&row["value"]),
                    })
                    .collect()
            })
            .unwrap_or_default(),
        memory: hex_decode(value["memory"].as_str().unwrap_or("")),
        memory_size: value["memory_size"].as_u64().unwrap_or(0) as usize,
        source_key: value["source_key"].as_str().map(str::to_string),
        line: value["line"].as_u64().unwrap_or(0) as usize,
        contract_name: value["contract_name"].as_str().map(str::to_string),
        function,
        backtrace: value["backtrace"]
            .as_array()
            .map(|rows| {
                rows.iter()
                    .map(|row| BacktraceRow {
                        index: row["index"].as_i64().unwrap_or(0),
                        name: row["name"].as_str().unwrap_or("").to_string(),
                        line: row["line"].as_u64().unwrap_or(0) as usize,
                        pc: row["pc"].as_u64().unwrap_or(0),
                        kind: row["kind"].as_str().unwrap_or("").to_string(),
                        detail: row["detail"].as_str().unwrap_or("").to_string(),
                        source_key: row["source_key"].as_str().map(str::to_string),
                    })
                    .collect()
            })
            .unwrap_or_default(),
        locals: value["locals"]
            .as_array()
            .map(|rows| {
                rows.iter()
                    .map(|row| LocalView {
                        name: row["name"].as_str().unwrap_or("").to_string(),
                        kind: row["kind"].as_str().unwrap_or("").to_string(),
                        available: row["available"].as_bool().unwrap_or(false),
                        position: row["position"].as_u64().map(|value| value as usize),
                        words: row["words"].as_u64().unwrap_or(0) as usize,
                    })
                    .collect()
            })
            .unwrap_or_default(),
        static_gas: value["static_gas"].as_u64(),
        gas_remaining: value["gas_remaining"].as_u64().unwrap_or(0),
        gas_limit: value["gas_limit"].as_u64().unwrap_or(0),
        depth: value["depth"].as_u64().unwrap_or(0),
        pc: value["pc"].as_u64().unwrap_or(0),
        is_static: value["is_static"].as_bool().unwrap_or(false),
        stop_reason: value["stop_reason"].as_str().unwrap_or("").to_string(),
        annotation: value["annotation"].as_str().unwrap_or("").to_string(),
    })
}

fn triplets(value: &Value) -> Vec<(String, String, String)> {
    value
        .as_array()
        .map(|rows| {
            rows.iter()
                .map(|row| {
                    let fields = row.as_array().expect("row triplet");
                    (
                        fields[0].as_str().unwrap_or("").to_string(),
                        fields[1].as_str().unwrap_or("").to_string(),
                        fields[2].as_str().unwrap_or("").to_string(),
                    )
                })
                .collect()
        })
        .unwrap_or_default()
}

fn gathered_from_json(value: &Value) -> GatheredPaneData {
    GatheredPaneData {
        disassembly: value["disassembly"]
            .as_array()
            .map(|rows| {
                rows.iter()
                    .map(|row| DisassemblyRow {
                        pc: row["pc"].as_u64().unwrap_or(0),
                        text: row["text"].as_str().unwrap_or("").to_string(),
                        current: row["current"].as_bool().unwrap_or(false),
                        jumpdest: row["jumpdest"].as_bool().unwrap_or(false),
                    })
                    .collect()
            })
            .unwrap_or_default(),
        storage: value["storage"]
            .as_array()
            .map(|rows| {
                rows.iter()
                    .map(|row| {
                        let fields = row.as_array().expect("storage row");
                        StorageRow {
                            slot: parse_u256(&fields[0]),
                            offset: fields[1].as_i64().unwrap_or(0) as i128,
                            name: fields[2].as_str().unwrap_or("").to_string(),
                            value: fields[4].as_str().unwrap_or("").to_string(),
                        }
                    })
                    .collect()
            })
            .unwrap_or_default(),
        state_vars: triplets(&value["state_vars"]),
        args: triplets(&value["args"]),
        locals: triplets(&value["locals"]),
        displays: value["displays"]
            .as_array()
            .map(|rows| {
                rows.iter()
                    .map(|row| {
                        let fields = row.as_array().expect("display row");
                        (
                            fields[0].as_str().unwrap_or("").to_string(),
                            fields[1].as_str().unwrap_or("").to_string(),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default(),
        selected: value["selected"].as_i64().unwrap_or(0),
    }
}

fn breakpoints_from_json(value: &Value) -> Vec<BreakpointView> {
    value
        .as_array()
        .map(|rows| {
            rows.iter()
                .map(|row| BreakpointView {
                    number: row["number"].as_u64().unwrap_or(0),
                    file_id: row["file_id"].as_i64().unwrap_or(0),
                    line: row["line"].as_u64().unwrap_or(0) as usize,
                })
                .collect()
        })
        .unwrap_or_default()
}

fn gas_from_json(value: &Value) -> BTreeMap<(i64, usize), u64> {
    value
        .as_object()
        .map(|map| {
            map.iter()
                .map(|(key, spent)| {
                    let (file_id, line) = key.split_once(':').expect("file:line");
                    (
                        (file_id.parse().expect("file id"), line.parse().expect("line")),
                        spent.as_u64().unwrap_or(0),
                    )
                })
                .collect()
        })
        .unwrap_or_default()
}

// ==================================================================
// replay executor
// ==================================================================

struct Outcome {
    line: String,
    result: CommandResult,
    frame: Option<FrameView>,
    file_id: i64,
    finished: bool,
    breakpoints: Vec<BreakpointView>,
    gathered: GatheredPaneData,
    source_text: Option<String>,
}

struct ReplayExecutor {
    frame: Option<FrameView>,
    file_id: i64,
    finished: bool,
    breakpoints: Vec<BreakpointView>,
    gathered: GatheredPaneData,
    source_text: Option<String>,
    gas_by_line: BTreeMap<(i64, usize), u64>,
    describe_stop: Vec<String>,
    outcomes: VecDeque<Outcome>,
    detached: bool,
}

impl ReplayExecutor {
    fn from_case(case: &Value) -> Self {
        let initial = &case["initial"];
        let mut outcomes = VecDeque::new();
        for record in case["commands"].as_array().expect("commands") {
            outcomes.push_back(Outcome {
                line: record["line"].as_str().expect("line").to_string(),
                result: CommandResult {
                    lines: record["result"]["lines"]
                        .as_array()
                        .map(|lines| {
                            lines
                                .iter()
                                .map(|line| line.as_str().unwrap_or("").to_string())
                                .collect()
                        })
                        .unwrap_or_default(),
                    notice: record["result"]["notice"].as_str().map(str::to_string),
                    error: record["result"]["error"].as_str().map(str::to_string),
                    quit: record["result"]["quit"].as_bool().unwrap_or(false),
                },
                frame: frame_from_json(&record["frame_after"]),
                file_id: record["frame_after"]["file_id"].as_i64().unwrap_or(0),
                finished: record["finished"].as_bool().unwrap_or(false),
                breakpoints: breakpoints_from_json(record.get("breakpoints").unwrap_or(&Value::Null)),
                gathered: gathered_from_json(record.get("gathered").unwrap_or(&Value::Null)),
                source_text: record["source_text"].as_str().map(str::to_string),
            });
        }
        Self {
            frame: frame_from_json(&initial["frame"]),
            file_id: initial["frame"]["file_id"].as_i64().unwrap_or(0),
            finished: false,
            breakpoints: breakpoints_from_json(&initial["breakpoints"]),
            gathered: gathered_from_json(&initial["gathered"]),
            source_text: initial["source_text"].as_str().map(str::to_string),
            gas_by_line: gas_from_json(&initial["gas_by_line"]),
            describe_stop: initial["describe_stop"]
                .as_array()
                .map(|lines| {
                    lines
                        .iter()
                        .map(|line| line.as_str().unwrap_or("").to_string())
                        .collect()
                })
                .unwrap_or_default(),
            outcomes,
            detached: false,
        }
    }
}

impl CommandExecutor for ReplayExecutor {
    fn execute(&mut self, line: &str) -> CommandResult {
        let outcome = self
            .outcomes
            .pop_front()
            .unwrap_or_else(|| panic!("no recorded command left for {line:?}"));
        assert_eq!(
            outcome.line, line,
            "command sequence diverged: app ran {line:?}, reference recorded {:?}",
            outcome.line
        );
        self.frame = outcome.frame;
        self.file_id = outcome.file_id;
        self.finished = outcome.finished;
        self.breakpoints = outcome.breakpoints;
        self.gathered = outcome.gathered;
        if outcome.source_text.is_some() {
            self.source_text = outcome.source_text;
        }
        outcome.result
    }

    fn snapshot(&self) -> Option<&FrameView> {
        self.frame.as_ref()
    }

    fn file_id(&self) -> i64 {
        self.file_id
    }

    fn finished(&self) -> bool {
        self.finished
    }

    fn describe_stop(&mut self, _frame: &FrameView) -> Vec<String> {
        self.describe_stop.clone()
    }

    fn gather(&mut self, _frame: &FrameView) -> GatheredPaneData {
        self.gathered.clone()
    }

    fn source_text(&self, _source_key: &str) -> Option<String> {
        self.source_text.clone()
    }

    fn breakpoints(&self) -> Vec<BreakpointView> {
        self.breakpoints.clone()
    }

    fn gas_by_line(&self) -> BTreeMap<(i64, usize), u64> {
        self.gas_by_line.clone()
    }

    fn detach(&mut self) {
        self.detached = true;
    }
}

// ==================================================================
// key parsing
// ==================================================================

fn parse_key(name: &str) -> KeyEvent {
    let mut ctrl = false;
    let mut shift = false;
    let mut alt = false;
    let mut super_key = false;
    let mut rest = name;
    loop {
        if let Some(tail) = rest.strip_prefix("ctrl+") {
            ctrl = true;
            rest = tail;
        } else if let Some(tail) = rest.strip_prefix("shift+") {
            shift = true;
            rest = tail;
        } else if let Some(tail) = rest.strip_prefix("alt+") {
            alt = true;
            rest = tail;
        } else if let Some(tail) = rest.strip_prefix("super+") {
            super_key = true;
            rest = tail;
        } else {
            break;
        }
    }
    let code = match rest {
        "enter" => KeyCode::Enter,
        "escape" => KeyCode::Escape,
        "up" => KeyCode::Up,
        "down" => KeyCode::Down,
        "left" => KeyCode::Left,
        "right" => KeyCode::Right,
        "home" => KeyCode::Home,
        "end" => KeyCode::End,
        "backspace" => KeyCode::Backspace,
        "delete" => KeyCode::Delete,
        "tab" => KeyCode::Tab,
        "pageup" => KeyCode::PageUp,
        "pagedown" => KeyCode::PageDown,
        "space" => KeyCode::Char(' '),
        other if other.starts_with('f') && other[1..].chars().all(|ch| ch.is_ascii_digit()) => {
            KeyCode::F(other[1..].parse().expect("function key"))
        }
        other => {
            let mut chars = other.chars();
            let ch = chars.next().unwrap_or_else(|| panic!("empty key {name:?}"));
            assert!(chars.next().is_none(), "unsupported key name {name:?}");
            KeyCode::Char(ch)
        }
    };
    KeyEvent {
        code,
        ctrl,
        shift,
        alt,
        super_key,
    }
}

// ==================================================================
// screen comparison
// ==================================================================

fn color_key(color: RatatuiColor) -> Option<String> {
    match color {
        RatatuiColor::Reset => None,
        RatatuiColor::Indexed(index) => {
            if index < 16 {
                Some(format!("ansi:{index}"))
            } else {
                Some(format!("ansi256:{index}"))
            }
        }
        RatatuiColor::Rgb(red, green, blue) => Some(format!("#{red:02x}{green:02x}{blue:02x}")),
        other => Some(format!("{other:?}")),
    }
}

fn cell_style_key(cell: &ratatui::buffer::Cell) -> String {
    use ratatui::style::Modifier;
    let mut parts: Vec<String> = Vec::new();
    for (name, flag) in [
        ("bold", Modifier::BOLD),
        ("dim", Modifier::DIM),
        ("italic", Modifier::ITALIC),
        ("underline", Modifier::UNDERLINED),
        ("reverse", Modifier::REVERSED),
    ] {
        if cell.modifier.contains(flag) {
            parts.push(name.to_string());
        }
    }
    if let Some(fg) = color_key(cell.fg) {
        parts.push(format!("fg={fg}"));
    }
    if let Some(bg) = color_key(cell.bg) {
        parts.push(format!("bg={bg}"));
    }
    if parts.is_empty() { "default".to_string() } else { parts.join(";") }
}

fn expected_cells(step: &Value) -> (Vec<Vec<(char, String)>>, usize, usize) {
    let screen = &step["screen"];
    let width = step["width"].as_u64().unwrap() as usize;
    let styles = screen["styles"].as_array().expect("styles");
    let mut rows = Vec::new();
    for row in screen["rows"].as_array().expect("rows") {
        let text: Vec<char> = row["text"].as_str().expect("row text").chars().collect();
        let mut cells = Vec::new();
        let mut offset = 0usize;
        for run in row["runs"].as_array().expect("runs") {
            let count = run[0].as_u64().expect("run count") as usize;
            let style = styles[run[1].as_u64().expect("style id") as usize]
                .as_str()
                .expect("style key")
                .to_string();
            for _ in 0..count {
                let ch = *text.get(offset).unwrap_or_else(|| {
                    panic!(
                        "row runs exceed recorded text (offset {offset}, text len {})",
                        text.len()
                    )
                });
                cells.push((ch, style.clone()));
                offset += 1;
            }
        }
        assert_eq!(offset, text.len(), "runs do not cover the recorded row text");
        rows.push(cells);
    }
    (rows, width, step["height"].as_u64().unwrap() as usize)
}

fn in_regions(x: usize, y: usize, regions: &[Vec<u64>]) -> bool {
    regions.iter().any(|rect| {
        let (rx, ry, rw, rh) = (rect[0] as usize, rect[1] as usize, rect[2] as usize, rect[3] as usize);
        x >= rx && x < rx + rw && y >= ry && y < ry + rh
    })
}

fn compare_screen(name: &str, step_index: usize, buffer: &Buffer, step: &Value) -> usize {
    let (expected, width, height) = expected_cells(step);
    assert_eq!(
        buffer.area.width as usize, width,
        "{name} step {step_index}: buffer width"
    );
    assert_eq!(
        buffer.area.height as usize, height,
        "{name} step {step_index}: buffer height"
    );
    let unsupported: Vec<Vec<u64>> = step["state"]["unsupported_regions"]
        .as_array()
        .map(|regions| {
            regions
                .iter()
                .map(|rect| {
                    rect.as_array()
                        .expect("rect")
                        .iter()
                        .map(|value| value.as_u64().expect("coord"))
                        .collect()
                })
                .collect()
        })
        .unwrap_or_default();
    let mut diffs: Vec<String> = Vec::new();
    let mut outside_diffs = 0usize;
    let mut inside_diffs = 0usize;
    for y in 0..height {
        for x in 0..width {
            let cell = &buffer[(x as u16, y as u16)];
            let actual_char = cell.symbol();
            let actual_style = cell_style_key(cell);
            if in_regions(x, y, &unsupported) {
                let matches = expected
                    .get(y)
                    .and_then(|row| row.get(x))
                    .map(|(ch, style)| actual_char == ch.to_string() && &actual_style == style)
                    .unwrap_or(false);
                if !matches {
                    inside_diffs += 1;
                }
                continue;
            }
            let (expected_char, expected_style) = expected[y][x].clone();
            let same = actual_char == expected_char.to_string() && actual_style == expected_style;
            if same {
                continue;
            }
            outside_diffs += 1;
            if diffs.len() < 25 {
                diffs.push(format!(
                    "  ({x},{y}) ours {actual_char:?} [{actual_style}] python {expected_char:?} [{expected_style}]"
                ));
            }
        }
    }
    if outside_diffs != 0 {
        panic!(
            "{name} step {step_index} ({}): {outside_diffs} cells differ outside the recorded unsupported regions\n{}",
            step["label"].as_str().unwrap_or(""),
            diffs.join("\n")
        );
    }
    if !unsupported.is_empty() {
        assert!(
            inside_diffs > 0,
            "{name} step {step_index}: the unsupported region is expected to differ (palette overlay), but every cell matched; the exclusion is stale"
        );
    }
    inside_diffs
}

// ==================================================================
// state comparison
// ==================================================================

fn expect_f32(name: &str, field: &str, actual: f32, expected: &Value) {
    let expected = expected.as_f64().unwrap_or(0.0) as f32;
    assert!(
        (actual - expected).abs() < 1e-3,
        "{name}: {field} ours {actual}, python {expected}"
    );
}

fn pane_id(name: &str) -> PaneId {
    match name {
        "source" => PaneId::Source,
        "disasm" => PaneId::Disasm,
        "stack" => PaneId::Stack,
        "memory" => PaneId::Memory,
        "callstack" => PaneId::Callstack,
        "variables" => PaneId::Variables,
        "storage" => PaneId::Storage,
        "log" => PaneId::Log,
        other => panic!("unknown pane {other}"),
    }
}

fn compare_state(name: &str, step_index: usize, app: &App, step: &Value) {
    let state = &step["state"];
    let label = format!(
        "{name} step {step_index} ({})",
        step["label"].as_str().unwrap_or("")
    );
    let focused = state["focused"].as_str().map(str::to_string);
    assert_eq!(app.focused_name(), focused, "{label}: focus");
    assert_eq!(
        app.screen_name(),
        state["screen"].as_str().unwrap_or("Screen"),
        "{label}: active screen"
    );
    assert_eq!(
        app.show_lowlevel,
        state["show_lowlevel"].as_bool().unwrap_or(true),
        "{label}: show_lowlevel"
    );
    assert_eq!(app.busy, state["busy"].as_bool().unwrap_or(false), "{label}: busy");
    assert_eq!(
        app.pending_startup.len(),
        state["pending_startup"].as_array().map(Vec::len).unwrap_or(0),
        "{label}: pending startup queue"
    );
    assert_eq!(
        app.prompt.value(),
        state["prompt"]["value"].as_str().unwrap_or(""),
        "{label}: prompt value"
    );
    assert_eq!(
        app.prompt.cursor() as u64,
        state["prompt"]["cursor"].as_u64().unwrap_or(0),
        "{label}: prompt cursor"
    );
    let expected_cursor = &state["prompt"]["screen_cursor"];
    let (cursor_x, cursor_y) = app.prompt_screen_cursor();
    assert_eq!(
        (cursor_x as u64, cursor_y as u64),
        (
            expected_cursor[0].as_u64().unwrap_or(0),
            expected_cursor[1].as_u64().unwrap_or(0)
        ),
        "{label}: Input cursor screen offset"
    );
    let history: Vec<String> = state["history"]
        .as_array()
        .map(|rows| rows.iter().map(|row| row.as_str().unwrap_or("").to_string()).collect())
        .unwrap_or_default();
    assert_eq!(app.history, history, "{label}: history");
    assert_eq!(
        app.history_pos as u64,
        state["history_pos"].as_u64().unwrap_or(0),
        "{label}: history position"
    );
    assert_eq!(
        app.last_command,
        state["last_command"].as_str().unwrap_or(""),
        "{label}: last command"
    );
    let log = &state["log"];
    expect_f32(&label, "log scroll x", app.pane(PaneId::Log).scroll_x, &log["scroll"][0]);
    expect_f32(&label, "log scroll y", app.pane(PaneId::Log).scroll_y, &log["scroll"][1]);
    assert_eq!(
        app.pane(PaneId::Log).max_scroll_y() as f64,
        log["max_scroll_y"].as_f64().unwrap_or(0.0),
        "{label}: log max scroll"
    );
    assert_eq!(
        app.log_lines.len() as u64,
        log["lines"].as_u64().unwrap_or(0),
        "{label}: log line count"
    );
    for (pane_name, expected) in state["panes"].as_object().expect("panes") {
        let id = pane_id(pane_name);
        let pane = app.pane(id);
        let geom = app.pane_geometry(id);
        let region = app.pane_region(id);
        let expected_region = expected["region"].as_array().expect("region");
        assert_eq!(
            [
                region.x as u64,
                region.y as u64,
                region.width as u64,
                region.height as u64
            ],
            [
                expected_region[0].as_u64().unwrap_or(0),
                expected_region[1].as_u64().unwrap_or(0),
                expected_region[2].as_u64().unwrap_or(0),
                expected_region[3].as_u64().unwrap_or(0),
            ],
            "{label}: {pane_name} region"
        );
        let expected_size = expected["size"].as_array().expect("size");
        assert_eq!(
            [geom.size_width as u64, geom.size_height as u64],
            [
                expected_size[0].as_u64().unwrap_or(0),
                expected_size[1].as_u64().unwrap_or(0)
            ],
            "{label}: {pane_name} size"
        );
        let expected_virtual = expected["virtual"].as_array().expect("virtual");
        assert_eq!(
            [pane.virtual_width as u64, pane.virtual_height as u64],
            [
                expected_virtual[0].as_u64().unwrap_or(0),
                expected_virtual[1].as_u64().unwrap_or(0)
            ],
            "{label}: {pane_name} virtual size"
        );
        expect_f32(&label, &format!("{pane_name} scroll x"), pane.scroll_x, &expected["scroll"][0]);
        expect_f32(&label, &format!("{pane_name} scroll y"), pane.scroll_y, &expected["scroll"][1]);
        assert_eq!(
            pane.at_anchor(),
            expected["at_anchor"].as_bool().unwrap_or(true),
            "{label}: {pane_name} at_anchor"
        );
        assert_eq!(
            pane_spec_title(id),
            expected["title"].as_str().unwrap_or(""),
            "{label}: {pane_name} title"
        );
        assert_eq!(
            pane.subtitle,
            expected["subtitle"].as_str().unwrap_or(""),
            "{label}: {pane_name} subtitle"
        );
    }
    let selection = state["selection"].as_str().map(str::to_string);
    assert_eq!(app.selected_text(), selection, "{label}: selection text");
    let palette = &state["palette"];
    assert_eq!(
        app.palette_open(),
        palette["open"].as_bool().unwrap_or(false),
        "{label}: palette open"
    );
    if let Some(palette_state) = &app.palette {
        assert_eq!(
            palette_state.query,
            palette["query"].as_str().unwrap_or(""),
            "{label}: palette query"
        );
    }
}

fn pane_spec_title(id: PaneId) -> String {
    let spec: PaneSpec = chasm_debugger::ui::app::pane_spec(id);
    spec.title.to_string()
}

// ==================================================================
// replay
// ==================================================================

fn run_action(app: &mut App, action: &Value) {
    match action["kind"].as_str().expect("action kind") {
        "keys" | "text" => {
            for key in action["keys"].as_array().expect("keys") {
                app.handle_key(parse_key(key.as_str().expect("key name")));
                app.execute_effects();
            }
        }
        "resize" => {
            app.resize(
                action["width"].as_u64().expect("width") as u16,
                action["height"].as_u64().expect("height") as u16,
            );
        }
        "wheel" => {
            for _ in 0..action["count"].as_u64().unwrap_or(1) {
                app.wheel(
                    action["x"].as_u64().expect("x") as u16,
                    action["y"].as_u64().expect("y") as u16,
                    action["down"].as_bool().unwrap_or(true),
                );
            }
        }
        "click" => {
            let x = action["x"].as_u64().expect("x") as u16;
            let y = action["y"].as_u64().expect("y") as u16;
            app.mouse_down(x, y);
            app.mouse_up(x, y);
        }
        "drag" => {
            app.mouse_down(
                action["x1"].as_u64().expect("x1") as u16,
                action["y1"].as_u64().expect("y1") as u16,
            );
            app.mouse_up(
                action["x2"].as_u64().expect("x2") as u16,
                action["y2"].as_u64().expect("y2") as u16,
            );
        }
        "settle" => {}
        other => panic!("unknown action kind {other:?}"),
    }
    app.execute_effects();
}

#[test]
fn parity_tui_app_screens_and_state() {
    let cases = cases();
    assert!(cases.len() >= 5, "reference must carry the scripted cases");
    let mut compared_steps = 0usize;
    let mut compared_cells = 0usize;
    let mut palette_cells = 0usize;
    for case in &cases {
        let name = case["name"].as_str().expect("case name").to_string();
        let width = case["width"].as_u64().expect("width") as u16;
        let height = case["height"].as_u64().expect("height") as u16;
        let startup: Vec<String> = case["startup_commands"]
            .as_array()
            .map(|rows| rows.iter().map(|row| row.as_str().unwrap_or("").to_string()).collect())
            .unwrap_or_default();
        let executor = ReplayExecutor::from_case(case);
        let mut app = App::new(
            Box::new(executor),
            InitialEvent::Paused,
            startup,
            width,
            height,
        );
        app.execute_effects();
        assert!(
            app.take_effects().is_empty(),
            "{name}: mount left effects queued"
        );

        for (index, step) in case["steps"].as_array().expect("steps").iter().enumerate() {
            run_action(&mut app, &step["action"]);
            assert!(
                app.take_effects().is_empty(),
                "{name} step {index}: effects left after the action"
            );
            if app.width != step["width"].as_u64().unwrap() as u16
                || app.height != step["height"].as_u64().unwrap() as u16
            {
                app.resize(
                    step["width"].as_u64().unwrap() as u16,
                    step["height"].as_u64().unwrap() as u16,
                );
            }
            let backend = TestBackend::new(app.width, app.height);
            let mut terminal = Terminal::new(backend).expect("terminal");
            terminal
                .draw(|frame| render::draw_frame(&app, frame))
                .expect("draw");
            let buffer = terminal.backend().buffer().clone();
            palette_cells += compare_screen(&name, index, &buffer, step);
            let expected_cursor = &step["state"]["prompt"]["screen_cursor"];
            let position = terminal.backend().cursor_position();
            assert_eq!(
                (position.x as u64, position.y as u64),
                (
                    expected_cursor[0].as_u64().unwrap_or(0),
                    expected_cursor[1].as_u64().unwrap_or(0)
                ),
                "{name} step {index}: terminal cursor position"
            );
            compare_state(&name, index, &app, step);
            compared_steps += 1;
            compared_cells += (app.width as usize) * (app.height as usize);
        }

        // Every recorded command ran, and the session ended where the reference ended.
        let final_payload = &case["final"];
        assert_eq!(
            app.frame,
            frame_from_json(&final_payload["frame"]),
            "{name}: final snapshot"
        );
        app.detach();
    }
    println!(
        "parity_tui_app: {} cases, {compared_steps} steps, {compared_cells} cells compared, {palette_cells} palette-overlay cells excluded",
        cases.len()
    );
}

/// The command F9 builds must be the same one the Python app ran; the replay executor
/// asserts it, but check the shape here too so a broken record fails with a clear text.
#[test]
fn toggle_breakpoint_builds_gdb_commands() {
    struct Stub {
        frame: FrameView,
        breakpoints: Vec<BreakpointView>,
    }
    impl CommandExecutor for Stub {
        fn execute(&mut self, _line: &str) -> CommandResult {
            CommandResult::new()
        }
        fn snapshot(&self) -> Option<&FrameView> {
            Some(&self.frame)
        }
        fn file_id(&self) -> i64 {
            0
        }
        fn finished(&self) -> bool {
            false
        }
        fn describe_stop(&mut self, _frame: &FrameView) -> Vec<String> {
            Vec::new()
        }
        fn gather(&mut self, _frame: &FrameView) -> GatheredPaneData {
            GatheredPaneData::default()
        }
        fn source_text(&self, _key: &str) -> Option<String> {
            Some(String::new())
        }
        fn breakpoints(&self) -> Vec<BreakpointView> {
            self.breakpoints.clone()
        }
        fn gas_by_line(&self) -> BTreeMap<(i64, usize), u64> {
            BTreeMap::new()
        }
    }
    let frame = FrameView {
        line: 46,
        source_key: Some("Bank.sol".to_string()),
        ..FrameView::default()
    };
    let mut app = App::new(
        Box::new(Stub {
            frame,
            breakpoints: Vec::new(),
        }),
        InitialEvent::Paused,
        Vec::new(),
        80,
        24,
    );
    app.execute_effects();
    app.handle_key(KeyEvent::new(KeyCode::F(9)));
    let effects = app.take_effects();
    assert_eq!(
        effects,
        vec![Effect::RunCommand {
            line: "break Bank.sol:46".to_string(),
            echo: true
        }]
    );
    let mut app = App::new(
        Box::new(Stub {
            frame: FrameView {
                line: 46,
                source_key: Some("Bank.sol".to_string()),
                ..FrameView::default()
            },
            breakpoints: vec![BreakpointView {
                number: 3,
                file_id: 0,
                line: 46,
            }],
        }),
        InitialEvent::Paused,
        Vec::new(),
        80,
        24,
    );
    app.execute_effects();
    app.handle_key(KeyEvent::new(KeyCode::F(9)));
    assert_eq!(
        app.take_effects(),
        vec![Effect::RunCommand {
            line: "delete 3".to_string(),
            echo: true
        }]
    );
}

/// `ctrl+c` copies while a selection exists and quits otherwise; `super+c` only copies.
#[test]
fn ctrl_c_copies_a_selection_and_otherwise_quits() {
    struct Stub {
        frame: FrameView,
    }
    impl CommandExecutor for Stub {
        fn execute(&mut self, _line: &str) -> CommandResult {
            CommandResult::new()
        }
        fn snapshot(&self) -> Option<&FrameView> {
            Some(&self.frame)
        }
        fn file_id(&self) -> i64 {
            0
        }
        fn finished(&self) -> bool {
            false
        }
        fn describe_stop(&mut self, _frame: &FrameView) -> Vec<String> {
            Vec::new()
        }
        fn gather(&mut self, _frame: &FrameView) -> GatheredPaneData {
            GatheredPaneData::default()
        }
        fn source_text(&self, _key: &str) -> Option<String> {
            None
        }
        fn breakpoints(&self) -> Vec<BreakpointView> {
            Vec::new()
        }
        fn gas_by_line(&self) -> BTreeMap<(i64, usize), u64> {
            BTreeMap::new()
        }
    }

    fn stub() -> Stub {
        Stub {
            frame: FrameView {
                line: 0,
                ..FrameView::default()
            },
        }
    }

    let mut app = App::new(Box::new(stub()), InitialEvent::None, Vec::new(), 80, 24);
    app.execute_effects();
    app.handle_key(KeyEvent::ctrl(KeyCode::Char('c')));
    assert_eq!(app.take_effects(), vec![Effect::Quit]);

    let mut app = App::new(Box::new(stub()), InitialEvent::None, Vec::new(), 80, 24);
    app.execute_effects();
    // The no-source message gives the source pane text to select.
    app.selections = vec![(0, Selection::from_offsets((0, 0), (12, 0)))];
    let selected = app.selected_text().expect("selection text");
    assert!(selected.starts_with("no Solidity"), "{selected:?}");
    app.handle_key(KeyEvent::ctrl(KeyCode::Char('c')));
    assert_eq!(app.take_effects(), vec![Effect::Copy(selected)]);

    app.handle_key(KeyEvent::super_key(KeyCode::Char('c')));
    assert!(matches!(app.take_effects().as_slice(), [Effect::Copy(_)]));
}
