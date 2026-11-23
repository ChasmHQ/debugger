//! Differential replay of the stop-policy decisions recorded from Python.

use chasm_debugger::session::policy::{PolicySnapshot, StepMode, StopPolicy};
use serde_json::Value;

fn reference() -> Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference/policy.json");
    serde_json::from_slice(&std::fs::read(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))).expect("parse policy.json")
}

fn policy_from(state: &Value) -> StopPolicy {
    StopPolicy {
        mode: StepMode::parse(state["mode"].as_str().unwrap()).unwrap(),
        mode_depth: state["mode_depth"].as_u64().unwrap() as usize,
        mode_internal: state["mode_internal"].as_u64().unwrap() as usize,
        mode_key: state["mode_key"].as_array().map(|key| (key[0].as_i64().unwrap(), key[1].as_u64().unwrap() as usize)),
        mode_target_pc: state["target_pc"].as_u64().map(|pc| pc as usize),
        pending_count: state["pending_count"].as_i64().unwrap(),
        opening_stop_pending: state["opening"].as_bool().unwrap(),
        restart_opening: state["restart"].as_bool().unwrap(),
        armed: state["armed"].as_bool().unwrap(),
        stop_on_revert: state["stop_on_revert"].as_bool().unwrap(),
        raw_entry_pending: state["raw_entry"].as_bool().unwrap(),
    }
}

fn snapshot_from(state: &Value) -> PolicySnapshot {
    PolicySnapshot {
        stop_reason: state["stop_reason"].as_str().unwrap().to_string(),
        has_source: state["has_source"].as_bool().unwrap(),
        file_id: state["file_id"].as_i64().unwrap(),
        line: state["line"].as_u64().unwrap() as usize,
        depth: state["depth"].as_u64().unwrap() as usize,
        pc: state["pc"].as_u64().unwrap() as usize,
        mnemonic: state["mnemonic"].as_str().unwrap().to_string(),
    }
}

fn hits_from(state: &Value) -> Vec<u64> {
    state["hits"].as_array().map(|hits| hits.iter().map(|hit| hit.as_u64().unwrap()).collect()).unwrap_or_default()
}

fn surface(policy: &mut StopPolicy, state: &Value) -> bool {
    let snapshot = snapshot_from(state);
    let hits = hits_from(state);
    policy.should_surface(
        state["reason"].as_str().unwrap(),
        &snapshot,
        &hits,
        state["breakpoints"].as_bool().unwrap(),
        state["dispatcher"].as_bool().unwrap(),
        state["internal_len"].as_u64().unwrap() as usize,
    )
}

fn check_after(policy: &StopPolicy, expected: &Value, label: &str) {
    assert_eq!(policy.pending_count, expected["pending_count"].as_i64().unwrap(), "pending_count {label}");
    assert_eq!(policy.mode_depth, expected["mode_depth"].as_u64().unwrap() as usize, "mode_depth {label}");
    let key = expected["mode_key"].as_array().map(|key| (key[0].as_i64().unwrap(), key[1].as_u64().unwrap() as usize));
    assert_eq!(policy.mode_key, key, "mode_key {label}");
    assert_eq!(policy.opening_stop_pending, expected["opening"].as_bool().unwrap(), "opening {label}");
    assert_eq!(policy.raw_entry_pending, expected["raw_entry"].as_bool().unwrap(), "raw_entry {label}");
}

#[test]
fn stop_policy_cases_match_the_python_reference() {
    for (index, case) in reference()["cases"].as_array().unwrap().iter().enumerate() {
        let mut policy = policy_from(case);
        let result = surface(&mut policy, case);
        let label = format!(
            "case {index} ({} / {} / hits {:?} / line {} / depth {})",
            case["mode"].as_str().unwrap(),
            case["reason"].as_str().unwrap(),
            hits_from(case),
            case["line"],
            case["depth"]
        );
        assert_eq!(result, case["surface"].as_bool().unwrap(), "surface {label}");
        check_after(&policy, &case["after"], &label);
    }
}

#[test]
fn stop_policy_sequences_match_the_python_reference() {
    for run in reference()["sequences"].as_array().unwrap() {
        let steps = run["steps"].as_array().unwrap();
        let mut policy = policy_from(&steps[0]);
        for (index, (step, expected)) in steps.iter().zip(run["outputs"].as_array().unwrap()).enumerate() {
            let result = surface(&mut policy, step);
            let label = format!("{} step {index}", run["label"].as_str().unwrap());
            assert_eq!(result, expected["surface"].as_bool().unwrap(), "surface {label}");
            check_after(&policy, &expected["after"], &label);
        }
    }
}
