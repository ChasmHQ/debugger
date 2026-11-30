//! The fullscreen app on a live session: `LiveExecutor` answers what the parity test's
//! replay executor answers from recordings, so the panes follow a real Bank run.
//!
//! The byte-for-byte screen gate is `parity_tui_app.rs`; this test proves the live seam:
//! keys reach the processor, the stop moves, and the source pane, call stack, status bar
//! and log redraw from the session.

use chasm_debugger::commands::live_seams;
use chasm_debugger::commands::processor::CommandProcessor;
use chasm_debugger::importer::load_build_info;
use chasm_debugger::session::evm::{LiveSession, SessionEvent};
use chasm_debugger::session::policy::StepMode;
use chasm_debugger::ui::app::render;
use chasm_debugger::ui::app::{App, InitialEvent, KeyCode, KeyEvent};
use chasm_debugger::ui::live::LiveExecutor;
use chasm_revm_core::{AccountSpec, CHEATCODE_ADDRESS, CONSOLE_ADDRESS, DEFAULT_CALLER, TransactionRequest};
use ratatui::Terminal;
use ratatui::backend::TestBackend;
use revm::primitives::{Bytes, U256};

fn hex_decode(text: &str) -> Vec<u8> {
    let digits = text.trim_start_matches("0x");
    (0..digits.len()).step_by(2).map(|index| u8::from_str_radix(&digits[index..index + 2], 16).unwrap()).collect()
}

fn screen(app: &App) -> String {
    let mut terminal = Terminal::new(TestBackend::new(app.width, app.height)).unwrap();
    terminal.draw(|frame| render::draw_frame(app, frame)).unwrap();
    let buffer = terminal.backend().buffer().clone();
    let mut text = String::new();
    for y in 0..buffer.area.height {
        for x in 0..buffer.area.width {
            text.push_str(buffer[(x, y)].symbol());
        }
        text.push('\n');
    }
    text
}

fn press(app: &mut App, code: KeyCode) {
    app.handle_key(KeyEvent::new(code));
    app.execute_effects();
}

#[test]
fn the_tui_follows_a_live_bank_session() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/parity/reference");
    let project = load_build_info(&root.join("bank-build-info.json")).expect("build-info");
    let deposit = hex_decode(&project.artifact("Bank").expect("Bank").method_identifiers["deposit()"]);
    let flow: serde_json::Value = serde_json::from_slice(&std::fs::read(root.join("flow.json")).unwrap()).unwrap();
    let setup = &flow["scenarios"][3]["setup"];

    let mut caller = AccountSpec::new(DEFAULT_CALLER, Bytes::new());
    caller.balance = U256::MAX;
    let accounts = vec![caller, AccountSpec::new(CHEATCODE_ADDRESS, Bytes::from_static(&[0x00])), AccountSpec::new(CONSOLE_ADDRESS, Bytes::from_static(&[0x00]))];
    let mut session = LiveSession::new(project, accounts, false);
    session.armed = true;
    let mut bank = None;
    for (index, request) in setup.as_array().unwrap().iter().enumerate() {
        session.transact(TransactionRequest::create(DEFAULT_CALLER, hex_decode(request["data"].as_str().unwrap()))).unwrap();
        let SessionEvent::Finished(finished) = session.run(StepMode::Run, 1, None).unwrap() else { panic!("setup paused") };
        if index == 0 {
            bank = finished.created_address;
        }
    }
    session.break_at_line("Bank.sol", 46, false, None).unwrap();
    let mut transaction = TransactionRequest::call(DEFAULT_CALLER, bank.expect("Bank address"), deposit);
    transaction.value = U256::from(100u8);
    transaction.gas_limit = 30_000_000;
    session.transact(transaction).unwrap();
    assert!(matches!(session.run(StepMode::Run, 1, None).unwrap(), SessionEvent::Paused(_)));

    let mut processor = CommandProcessor::new(session);
    live_seams::install(&mut processor);
    let mut app = App::new(Box::new(LiveExecutor::new(processor)), InitialEvent::Paused, vec!["p amount".to_string()], 150, 46);
    app.execute_effects();

    let first = screen(&app);
    assert!(first.contains("Breakpoint 1, Bank._credit(address, uint256) at Bank.sol:46"), "the first stop is logged:\n{first}");
    assert!(first.contains("*>   46"), "the source pane marks the breakpoint line as current:\n{first}");
    assert!(first.contains("local fee"), "the variables pane reads the frame's locals:\n{first}");
    assert!(first.contains("feeBps         25"), "the storage pane decodes the layout:\n{first}");
    assert!(first.contains("$1 = 100"), "the -x command ran against the live frame:\n{first}");
    assert!(first.contains("Bank.sol:46"), "the status bar names the stop:\n{first}");

    press(&mut app, KeyCode::F(8));
    let after_next = screen(&app);
    assert_ne!(first, after_next, "F8 moved the stop and the panes redrew");
    assert!(after_next.contains("Bank.sol:"), "{after_next}");

    // Typed commands run on the processor and their output lands in the log.
    for character in "info locals".chars() {
        press(&mut app, KeyCode::Char(character));
    }
    press(&mut app, KeyCode::Enter);
    let after_info = screen(&app);
    assert!(after_info.contains("amount"), "info locals listed the frame's locals:\n{after_info}");

    // Continue runs the transaction to its end; the app reports it and stays up.
    press(&mut app, KeyCode::F(5));
    let finished = screen(&app);
    assert!(finished.contains("program finished"), "{finished}");
    assert!(app.exit_error().is_none());
}
