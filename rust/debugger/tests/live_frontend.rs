//! End-to-end check that the live adapters work together: a real paused Bank session,
//! the real evaluator (through solc), the real cheat table, inline assembly, and reset.
//!
//! The differential gates compare each module against Python with recorded stubs; this
//! test is the other half — that the pieces a console actually installs talk to each
//! other through `CommandProcessor`.

use chasm_debugger::commands::live_seams;
use chasm_debugger::commands::processor::CommandProcessor;
use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, StateCommand, TransactionRequest};
use revm::primitives::{Bytes, U256};

fn hex_decode(text: &str) -> Vec<u8> {
    let text = text.strip_prefix("0x").unwrap_or(text);
    (0..text.len()).step_by(2).map(|index| u8::from_str_radix(&text[index..index + 2], 16).unwrap()).collect()
}

#[test]
fn a_live_processor_evaluates_cheats_and_assembles() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference");
    let project = load_build_info(&root.join("bank-build-info.json")).expect("build-info");
    let deposit = {
        let bank = project.artifact("Bank").expect("Bank artifact");
        hex_decode(&bank.method_identifiers["deposit()"])
    };
    let flow: serde_json::Value = serde_json::from_slice(&std::fs::read(root.join("flow.json")).unwrap()).unwrap();
    let setup = &flow["scenarios"][3]["setup"];

    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project, accounts, false);
    session.armed = true;
    let mut bank = None;
    for (index, request) in setup.as_array().unwrap().iter().enumerate() {
        let data = hex_decode(request["data"].as_str().unwrap());
        session.transact(TransactionRequest::create(DEFAULT_CALLER, data)).unwrap();
        let SessionEvent::Finished(finished) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("setup paused") };
        assert!(finished.success, "setup create failed");
        if index == 0 {
            bank = finished.created_address;
        }
    }
    let bank = bank.expect("Bank address");

    session.break_at_line("Bank.sol", 46, false, None).unwrap();

    let mut transaction = TransactionRequest::call(DEFAULT_CALLER, bank, deposit);
    transaction.value = U256::from(100u8);
    transaction.gas_limit = 30_000_000;
    session.transact(transaction.clone()).unwrap();
    assert!(matches!(session.run(StepMode::Run, 1, None).unwrap(), SessionEvent::Paused(_)));

    let mut processor = CommandProcessor::new(session);
    live_seams::install(&mut processor);
    live_seams::record_target(&mut processor, transaction);

    // The real evaluator: a state variable and a frame local.
    let result = processor.execute("p totalDeposits");
    assert!(result.error.is_none(), "{:?}", result.error);
    let text = result.lines.join("\n");
    assert!(text.contains('0'), "p totalDeposits printed {text:?}");
    let result = processor.execute("p amount");
    assert!(result.lines.join("\n").contains("100"), "p amount printed {:?}", result.lines);

    // The real cheat table: warp the block timestamp and read it back.
    let result = processor.execute("vm.warp(12345)");
    assert!(result.error.is_none(), "{:?}", result.error);
    match processor.session.engine().state(StateCommand::ReadTimestamp) {
        Ok(chasm_revm_core::CommandValue::Word(value)) => assert_eq!(value, U256::from(12345u64)),
        other => panic!("timestamp read: {other:?}"),
    }

    // The real assembler: one Yul statement against the live frame.
    let result = processor.execute("asm mstore(0, 42)");
    assert!(result.error.is_none(), "{:?}", result.error);
    let memory = processor.session.read_memory(0, 32, None).unwrap();
    assert_eq!(U256::from_be_slice(&memory), U256::from(42u8));

    // Reset replays the recorded transaction and stops again at the breakpoint.
    let result = processor.execute("reset");
    assert!(result.error.is_none(), "{:?}", result.error);
    assert!(processor.session.is_paused(), "reset left the session running");
}

/// Python's `RevmTestsDriver` runs several transactions inside one session run, so
/// `continue` from the first transaction's pause lands on the next one's breakpoint.
#[test]
fn a_driver_carries_continue_into_the_next_transaction() {
    use chasm_debugger::session::evm::TransactionDriver;

    struct Queue(Vec<TransactionRequest>);

    impl TransactionDriver for Queue {
        fn on_finished(&mut self, session: &mut LiveSession, finished: &chasm_revm_core::Finished) -> Result<bool, String> {
            if !finished.success {
                return Err("transaction reverted".to_string());
            }
            match self.0.pop() {
                Some(next) => session.transact(next).map(|_| true),
                None => Ok(false),
            }
        }
    }

    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference");
    let project = load_build_info(&root.join("bank-build-info.json")).expect("build-info");
    let flow: serde_json::Value = serde_json::from_slice(&std::fs::read(root.join("flow.json")).unwrap()).unwrap();
    let deposit = hex_decode(&project.artifact("Bank").expect("Bank").method_identifiers["deposit()"]);
    let create = hex_decode(flow["scenarios"][3]["setup"][0]["data"].as_str().unwrap());

    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let mut session = LiveSession::new(project, vec![caller], false);
    session.armed = true;
    session.transact(TransactionRequest::create(DEFAULT_CALLER, create)).unwrap();
    let SessionEvent::Finished(created) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("create paused") };
    let bank = created.created_address.expect("Bank address");

    let deposit_of = |value: u8| {
        let mut transaction = TransactionRequest::call(DEFAULT_CALLER, bank, deposit.clone());
        transaction.value = U256::from(value);
        transaction.gas_limit = 30_000_000;
        transaction
    };
    session.break_at_line("Bank.sol", 46, false, None).unwrap();
    // Popped from the end: the second deposit carries 20.
    session.set_driver(Box::new(Queue(vec![deposit_of(20)])));
    session.transact(deposit_of(10)).unwrap();

    let SessionEvent::Paused(first) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("first deposit did not stop") };
    assert_eq!(first.value, U256::from(10u8));
    let SessionEvent::Paused(second) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("continue did not reach the second deposit") };
    assert_eq!(second.value, U256::from(20u8), "continue crossed into the queued transaction");
    assert!(matches!(session.run(StepMode::Run, 1, None).unwrap(), SessionEvent::Finished(_)));
    assert!(session.exit_error.is_none());
}

/// Python's `reset_chain` between tests: the same create lands at the same address on a
/// fresh chain, and the old contract is gone.
#[test]
fn reset_chain_redeploys_at_the_same_address_on_clean_state() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference");
    let project = load_build_info(&root.join("bank-build-info.json")).expect("build-info");
    let flow: serde_json::Value = serde_json::from_slice(&std::fs::read(root.join("flow.json")).unwrap()).unwrap();
    let create = hex_decode(flow["scenarios"][3]["setup"][0]["data"].as_str().unwrap());
    let accounts = || {
        let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
        caller.balance = U256::MAX;
        vec![caller]
    };
    let mut session = LiveSession::new(project, accounts(), false);
    session.armed = true;
    let mut deploy = |session: &mut LiveSession| {
        session.transact(TransactionRequest::create(DEFAULT_CALLER, create.clone())).unwrap();
        let SessionEvent::Finished(finished) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("create paused") };
        finished.created_address.expect("created")
    };
    let first = deploy(&mut session);
    let second = deploy(&mut session);
    assert_ne!(first, second, "a second create on the same chain moves the nonce");
    session.reset_chain(accounts()).unwrap();
    match session.engine().state(StateCommand::ReadCode(first)) {
        Ok(chasm_revm_core::CommandValue::Bytes(code)) => assert!(code.is_empty(), "the old contract survived the reset"),
        other => panic!("code read: {other:?}"),
    }
    assert_eq!(deploy(&mut session), first, "a fresh chain deploys at the first address again");
}

/// `info gas` and the worker's gas pane rank with Python's stable sort: highest first,
/// equal gas in the order the key was first charged, not the map's key order.
#[test]
fn gas_ties_keep_first_seen_order() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference");
    let project = load_build_info(&root.join("bank-build-info.json")).expect("build-info");
    let mut session = LiveSession::new(project, Vec::new(), false);
    for (name, gas) in [("SSTORE", 5u64), ("ADD", 3), ("MUL", 5), ("CALL", 3)] {
        session.gas_opcode_order.push(name.to_string());
        session.gas_by_opcode.insert(name.to_string(), gas);
    }
    let ranked: Vec<String> = session.gas_opcodes_ranked().into_iter().map(|(name, _)| name).collect();
    // Key order would give ADD, CALL / MUL, SSTORE; first-seen keeps SSTORE before MUL.
    assert_eq!(ranked, ["SSTORE", "MUL", "ADD", "CALL"]);
}
