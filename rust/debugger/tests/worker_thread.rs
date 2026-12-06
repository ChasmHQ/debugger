//! The command worker: a long command runs off the UI thread, so the app keeps painting
//! `running ...` and handling keys while it runs, and delivers the result afterwards
//! (Textual's `@work(thread=True)` `_execute` and its `CommandDone`).

use std::collections::BTreeMap;
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chasm_debugger::ui::app::render::draw;
use chasm_debugger::ui::app::{
    App, BreakpointView, CommandExecutor, CommandResult, GatheredPaneData, InitialEvent, KeyCode, KeyEvent,
};
use chasm_debugger::ui::layout::FrameView;
use ratatui::buffer::Buffer;
use ratatui::layout::Rect;

/// An executor whose commands wait for the test to release them, in order.
struct Gated {
    frame: FrameView,
    started: Sender<String>,
    release: Arc<Mutex<Receiver<()>>>,
}

impl CommandExecutor for Gated {
    fn execute(&mut self, line: &str) -> CommandResult {
        self.started.send(line.to_string()).unwrap();
        // A bounded wait, so a test that fails before releasing the command cannot hang.
        let released = self.release.lock().unwrap().recv_timeout(Duration::from_secs(20));
        if released.is_err() {
            panic!("the test never released {line:?}");
        }
        if line == "boom" {
            panic!("the evm exploded");
        }
        CommandResult { lines: vec![format!("ran {line}")], ..CommandResult::default() }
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
        Vec::new()
    }
    fn gas_by_line(&self) -> BTreeMap<(i64, usize), u64> {
        BTreeMap::new()
    }
}

fn app() -> (App, Receiver<String>, Sender<()>) {
    let (started, started_rx) = channel();
    let (release_tx, release_rx) = channel();
    let executor = Gated {
        frame: FrameView { line: 1, source_key: Some("A.sol".to_string()), ..FrameView::default() },
        started,
        release: Arc::new(Mutex::new(release_rx)),
    };
    let app = App::new(Box::new(executor), InitialEvent::Paused, Vec::new(), 100, 30);
    (app, started_rx, release_tx)
}

fn screen(app: &App) -> String {
    let mut buffer = Buffer::empty(Rect::new(0, 0, 100, 30));
    draw(app, &mut buffer);
    (0..30)
        .map(|y| (0..100).map(|x| buffer[(x, y)].symbol().to_string()).collect::<String>())
        .collect::<Vec<_>>()
        .join("\n")
}

fn type_command(app: &mut App, text: &str) {
    for ch in text.chars() {
        app.handle_key(KeyEvent { code: KeyCode::Char(ch), ctrl: false, shift: false, alt: false, super_key: false });
    }
    app.handle_key(KeyEvent { code: KeyCode::Enter, ctrl: false, shift: false, alt: false, super_key: false });
}

fn key(app: &mut App, code: KeyCode) {
    app.handle_key(KeyEvent::new(code));
}

fn enter_text(app: &mut App, text: &str) {
    for ch in text.chars() {
        key(app, KeyCode::Char(ch));
    }
}

#[test]
fn tab_completes_commands_and_info_without_running_them() {
    let (mut app, _, _) = app();
    enter_text(&mut app, "cont");
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "continue");
    assert!(app.take_effects().is_empty(), "completion must not execute the command");

    app.handle_key(KeyEvent::ctrl(KeyCode::Char('u')));
    enter_text(&mut app, "info loca");
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "info locals");
    assert!(app.take_effects().is_empty());

    app.handle_key(KeyEvent::ctrl(KeyCode::Char('u')));
    enter_text(&mut app, "i reg");
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "i registers", "Tab expands an alias when a longer name matches");
}

#[test]
fn tab_handles_ambiguity_selection_and_text_around_the_cursor() {
    let (mut app, _, _) = app();
    enter_text(&mut app, "co");
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "co");
    assert!(app.toast_regions().iter().any(|(toast, _)| toast.title == "Completions"));

    app.handle_key(KeyEvent::ctrl(KeyCode::Char('u')));
    enter_text(&mut app, "cont extra 名");
    for _ in 0..8 { key(&mut app, KeyCode::Left); }
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "continue extra 名");

    app.handle_key(KeyEvent::ctrl(KeyCode::Char('a')));
    app.handle_key(KeyEvent { code: KeyCode::Char('a'), ctrl: true, shift: true, alt: false, super_key: false });
    enter_text(&mut app, "continue");
    for _ in 0..5 { key(&mut app, KeyCode::Left); }
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "continue", "existing token suffix is not duplicated");

    app.handle_key(KeyEvent { code: KeyCode::Char('a'), ctrl: true, shift: true, alt: false, super_key: false });
    enter_text(&mut app, "cont");
    app.handle_key(KeyEvent { code: KeyCode::Char('a'), ctrl: true, shift: true, alt: false, super_key: false });
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "continue", "a selected prefix is replaced");
}

#[test]
fn tab_no_match_and_modified_tab_do_not_change_prompt() {
    let (mut app, _, _) = app();
    enter_text(&mut app, "名");
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "名");
    assert_eq!(app.take_effects(), vec![chasm_debugger::ui::app::Effect::Bell]);
    app.handle_key(KeyEvent { code: KeyCode::Tab, ctrl: false, shift: true, alt: false, super_key: false });
    assert_eq!(app.prompt.value(), "名");
    assert!(app.take_effects().is_empty());

    app.handle_key(KeyEvent::super_key(KeyCode::Char('p')));
    assert!(app.palette_open());
    key(&mut app, KeyCode::Tab);
    assert!(app.palette_open(), "prompt completion does not intercept the palette");
    assert_eq!(app.prompt.value(), "名");
}

fn wait_for(app: &mut App) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !app.poll_worker() {
        assert!(Instant::now() < deadline, "the worker never reported");
        std::thread::sleep(Duration::from_millis(2));
    }
}

#[test]
fn the_ui_keeps_painting_while_a_command_runs() {
    let (mut app, started, release) = app();
    type_command(&mut app, "continue");
    app.spawn_effects();
    assert_eq!(started.recv_timeout(Duration::from_secs(10)).unwrap(), "continue");

    // The command is still running: the status bar says so and the UI is not blocked.
    assert!(app.busy && app.worker_running());
    assert!(screen(&app).contains("running ..."), "the status bar shows the running state");
    assert!(!app.poll_worker(), "no result yet");

    // Completion uses the static command registry, not the locked live session.
    enter_text(&mut app, "cont");
    key(&mut app, KeyCode::Tab);
    assert_eq!(app.prompt.value(), "continue");
    app.handle_key(KeyEvent::ctrl(KeyCode::Char('u')));

    // Typing still edits the prompt, and a second command is refused with a bell.
    for ch in "abc".chars() {
        app.handle_key(KeyEvent { code: KeyCode::Char(ch), ctrl: false, shift: false, alt: false, super_key: false });
    }
    assert_eq!(app.prompt.value(), "abc");
    app.handle_key(KeyEvent { code: KeyCode::Enter, ctrl: false, shift: false, alt: false, super_key: false });
    app.spawn_effects();
    assert_eq!(app.bells, 1, "the busy guard rings the bell");
    assert!(started.try_recv().is_err(), "the second command did not start");

    // Resizing, toggling the low-level panes and drawing mid-command must not wait on
    // the busy session; if they did, this scoped thread would never report back.
    let (done_tx, done_rx) = channel();
    std::thread::scope(|scope| {
        scope.spawn(|| {
            app.resize(80, 24);
            app.handle_key(KeyEvent { code: KeyCode::F(2), ctrl: false, shift: false, alt: false, super_key: false });
            app.handle_key(KeyEvent { code: KeyCode::F(9), ctrl: false, shift: false, alt: false, super_key: false });
            app.refresh_panes();
            done_tx.send(()).unwrap();
        });
        let result = done_rx.recv_timeout(Duration::from_secs(5));
        // Release even on failure, so a regression cannot leave the scoped thread hung.
        release.send(()).unwrap();
        result.expect("the UI must not wait for the running command");
    });
    app.spawn_effects();
    assert_eq!(app.bells, 2, "F9 while busy rings the bell");


    wait_for(&mut app);
    assert!(!app.busy && !app.worker_running());
    let shown = screen(&app);
    assert!(shown.contains("ran continue"), "the output lands in the log:\n{shown}");
    assert!(shown.contains("(chasm) continue"), "the echo is added when the command is done:\n{shown}");
}

#[test]
fn a_worker_that_vanishes_does_not_wedge_the_prompt() {
    // The executor's thread dies without reporting (the sender is dropped): `busy` must
    // clear, or the prompt would ignore every key from then on.
    let (started, _started_rx) = channel();
    let (release_tx, release_rx) = channel::<()>();
    drop(release_tx);
    let executor = Gated {
        frame: FrameView { line: 1, source_key: Some("A.sol".to_string()), ..FrameView::default() },
        started,
        release: Arc::new(Mutex::new(release_rx)),
    };
    let mut app = App::new(Box::new(executor), InitialEvent::Paused, Vec::new(), 100, 30);
    type_command(&mut app, "step");
    // Take the queued command without running it, and leave a worker that is already gone.
    app.take_effects();
    app.orphan_worker();
    assert!(app.busy && app.worker_running());
    assert!(app.poll_worker(), "a vanished worker is reported once");
    // One report, then nothing: a second poll must not report again.
    assert!(!app.poll_worker(), "the vanished worker was reported twice");
    assert!(!app.busy && !app.worker_running());
    assert!(screen(&app).contains("the command worker stopped"));
}

#[test]
fn a_panicking_command_becomes_an_error_line() {
    let (mut app, started, release) = app();
    type_command(&mut app, "boom");
    app.spawn_effects();
    started.recv_timeout(Duration::from_secs(10)).unwrap();
    release.send(()).unwrap();
    wait_for(&mut app);
    assert!(!app.busy, "a dead worker must not leave the prompt wedged");
    assert!(screen(&app).contains("panic: the evm exploded"));
    // The session is still usable afterwards.
    type_command(&mut app, "next");
    app.spawn_effects();
    started.recv_timeout(Duration::from_secs(10)).unwrap();
    release.send(()).unwrap();
    wait_for(&mut app);
    assert!(screen(&app).contains("ran next"));
}
