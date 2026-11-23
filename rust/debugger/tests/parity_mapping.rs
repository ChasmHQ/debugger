//! Differential check of `mapping` and `disasm` against the recorded Python reference.
//!
//! `tests/parity/reference/modules.json` is produced by
//! `tests/parity/gen_mapping_reference.py` from the Python frontend, so this test is
//! the parity gate for the first ported modules and needs no Python at test time.

use chasm_debugger::disasm::{self, Disassembly};
use chasm_debugger::mapping::{self, LineIndex, parse_source_map};
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/modules.json");
    let bytes = std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    serde_json::from_slice(&bytes).expect("parse modules.json")
}

fn hex_lower(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn hex_decode(text: &str) -> Vec<u8> {
    assert!(text.len() % 2 == 0, "odd hex {text}");
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

#[test]
fn source_maps_match_the_python_reference() {
    for case in reference()["source_maps"].as_array().unwrap() {
        let input = case["input"].as_str().unwrap();
        let ours = parse_source_map(input);
        let theirs = case["entries"].as_array().unwrap();
        assert_eq!(ours.len(), theirs.len(), "entry count for {input:?}");
        for (index, (ours, theirs)) in ours.iter().zip(theirs).enumerate() {
            assert_eq!(ours.start, theirs["start"].as_i64().unwrap(), "start #{index} for {input:?}");
            assert_eq!(ours.length, theirs["length"].as_i64().unwrap(), "length #{index} for {input:?}");
            assert_eq!(ours.file_id, theirs["file_id"].as_i64().unwrap(), "file id #{index} for {input:?}");
            assert_eq!(ours.jump, theirs["jump"].as_str().unwrap(), "jump #{index} for {input:?}");
            assert_eq!(ours.modifier_depth, theirs["modifier_depth"].as_i64().unwrap(), "modifier depth #{index} for {input:?}");
            assert_eq!(ours.is_generated(), theirs["is_generated"].as_bool().unwrap(), "is_generated #{index} for {input:?}");
        }
    }
}

#[test]
fn instruction_pcs_and_disassembly_match_the_python_reference() {
    for case in reference()["codes"].as_array().unwrap() {
        let code_hex = case["code"].as_str().unwrap();
        let code = hex_decode(code_hex);
        let pcs: Vec<usize> = case["pcs"].as_array().unwrap().iter().map(|pc| pc.as_u64().unwrap() as usize).collect();
        assert_eq!(mapping::instruction_pcs(&code), pcs, "pcs for {code_hex}");

        let ours = disasm::disassemble(&code);
        let theirs = case["instructions"].as_array().unwrap();
        assert_eq!(ours.len(), theirs.len(), "instruction count for {code_hex}");
        for (index, (ours, theirs)) in ours.iter().zip(theirs).enumerate() {
            assert_eq!(ours.pc, theirs["pc"].as_u64().unwrap() as usize, "pc #{index} for {code_hex}");
            assert_eq!(ours.opcode, theirs["opcode"].as_u64().unwrap() as u8, "opcode #{index} for {code_hex}");
            assert_eq!(ours.mnemonic, theirs["mnemonic"].as_str().unwrap(), "mnemonic #{index} for {code_hex}");
            match &ours.immediate {
                None => assert!(theirs["immediate"].is_null(), "immediate #{index} for {code_hex}"),
                Some(immediate) => assert_eq!(hex_lower(immediate), theirs["immediate"].as_str().unwrap(), "immediate #{index} for {code_hex}"),
            }
            assert_eq!(ours.render(), theirs["render"].as_str().unwrap(), "render #{index} for {code_hex}");
            assert_eq!(ours.to_string(), theirs["text"].as_str().unwrap(), "text #{index} for {code_hex}");
        }

        let index = Disassembly::new(&code);
        assert_eq!(index.len(), ours.len(), "disassembly length for {code_hex}");
        for instruction in &ours {
            assert_eq!(index.at(instruction.pc).map(|found| found.pc), Some(instruction.pc));
        }
    }
}

#[test]
fn line_indexes_match_the_python_reference() {
    // The recorded ranges are the same for every case; the offsets are per case.
    let ranges = [(0i64, 5i64), (6, 4), (0, 0), (0, -3), (3, 100)];
    let lines = [0usize, 1, 2, 99];

    for case in reference()["line_indexes"].as_array().unwrap() {
        let text = case["text"].as_str().unwrap();
        let index = LineIndex::new(text);
        assert_eq!(index.line_count(), case["line_count"].as_u64().unwrap() as usize, "line count for {text:?}");

        let offsets: Vec<i64> = case["offsets"].as_array().unwrap().iter().map(|offset| offset.as_i64().unwrap()).collect();
        let expected: Vec<(usize, i64)> = case["line_col"]
            .as_array()
            .unwrap()
            .iter()
            .map(|value| (value[0].as_u64().unwrap() as usize, value[1].as_i64().unwrap()))
            .collect();
        let computed: Vec<(usize, i64)> = offsets.iter().map(|offset| index.line_col(*offset)).collect();
        assert_eq!(computed, expected, "line_col for {text:?}");

        let expected: Vec<(usize, usize)> = case["line_ranges"]
            .as_array()
            .unwrap()
            .iter()
            .map(|value| (value[0].as_u64().unwrap() as usize, value[1].as_u64().unwrap() as usize))
            .collect();
        let computed: Vec<(usize, usize)> = ranges.iter().map(|(start, length)| index.line_range(*start, *length)).collect();
        assert_eq!(computed, expected, "line_range for {text:?}");

        let expected: Vec<usize> = case["offsets_of_lines"].as_array().unwrap().iter().map(|line| line.as_u64().unwrap() as usize).collect();
        let computed: Vec<usize> = lines.iter().map(|line| index.offset_of_line(*line)).collect();
        assert_eq!(computed, expected, "offset_of_line for {text:?}");
    }
}

#[test]
fn opcode_names_match_the_python_table() {
    let reference = reference();
    let names = reference["opcodes"]["names"].as_object().unwrap();
    for opcode in 0u16..=255 {
        let expected = names.get(&opcode.to_string()).map(|name| name.as_str().unwrap());
        assert_eq!(disasm::opcode_name(opcode as u8), expected, "name for opcode {opcode:#04x}");
    }
    let call: Vec<u8> = reference["opcodes"]["call_opcodes"].as_array().unwrap().iter().map(|value| value.as_u64().unwrap() as u8).collect();
    let halt: Vec<u8> = reference["opcodes"]["halt_opcodes"].as_array().unwrap().iter().map(|value| value.as_u64().unwrap() as u8).collect();
    for opcode in 0u16..=255 {
        let opcode = opcode as u8;
        assert_eq!(disasm::is_call_opcode(opcode), call.contains(&opcode), "call opcode {opcode:#04x}");
        assert_eq!(disasm::is_halt_opcode(opcode), halt.contains(&opcode), "halt opcode {opcode:#04x}");
    }
}
