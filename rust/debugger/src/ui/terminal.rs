//! The real terminal driver: Crossterm input, Ratatui output, and a guaranteed restore.
//!
//! `run` owns raw mode, the alternate screen and (unless `--no-mouse`) mouse capture.
//! A [`TerminalGuard`] restores all three on normal exit and on an error return; a panic
//! hook restores them before the panic message is printed, so a crash cannot leave the
//! caller's terminal in raw mode. The loop is event-driven: `crossterm::event::poll`
//! blocks for an event (with a timeout only for the Input's cursor blink), and every
//! event redraws the frame.
//!
//! Commands run through [`App::execute_effects`] on the driver thread. Python runs them
//! on a Textual worker so the UI keeps repainting during a long `continue`; the recorded
//! screens are all at command boundaries, and the state transitions are identical.

use std::io::{self, Write};
use std::panic;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use crossterm::cursor::Show;
use crossterm::event::{
    self, DisableMouseCapture, EnableMouseCapture, Event, KeyCode as CrosstermKeyCode,
    KeyEvent as CrosstermKeyEvent, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind,
};
use crossterm::terminal::{
    EnterAlternateScreen, LeaveAlternateScreen, disable_raw_mode, enable_raw_mode,
};
use crossterm::execute;
use ratatui::Terminal;
use ratatui::backend::CrosstermBackend;

use crate::ui::app::{App, KeyCode, KeyEvent};

/// Whether the process is inside the alternate screen / raw mode.
static ACTIVE: AtomicBool = AtomicBool::new(false);

/// Restore the terminal without going through the guard, so the panic hook can call it.
fn restore_terminal() {
    if !ACTIVE.swap(false, Ordering::SeqCst) {
        return;
    }
    let _ = disable_raw_mode();
    let mut stdout = io::stdout();
    let _ = execute!(stdout, DisableMouseCapture, LeaveAlternateScreen, Show);
    let _ = stdout.flush();
}

/// Installs the panic hook once, chaining to whatever hook was there before.
fn install_panic_hook() {
    use std::sync::Once;
    static ONCE: Once = Once::new();
    ONCE.call_once(|| {
        let previous = panic::take_hook();
        panic::set_hook(Box::new(move |info| {
            restore_terminal();
            previous(info);
        }));
    });
}

/// Raw mode + alternate screen + optional mouse capture, restored on drop.
pub struct TerminalGuard {
    mouse: bool,
}

impl TerminalGuard {
    pub fn enter(mouse: bool) -> io::Result<Self> {
        install_panic_hook();
        enable_raw_mode()?;
        // Mark the terminal as active before any further fallible step, and undo the
        // partial entry if one fails: raw mode must never be left on by a `?`.
        ACTIVE.store(true, Ordering::SeqCst);
        let mut stdout = io::stdout();
        if let Err(error) = execute!(stdout, EnterAlternateScreen) {
            restore_terminal();
            return Err(error);
        }
        if mouse {
            if let Err(error) = execute!(stdout, EnableMouseCapture) {
                restore_terminal();
                return Err(error);
            }
        }
        Ok(Self { mouse })
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        let _ = self.mouse;
        restore_terminal();
    }
}

/// Base64 for an OSC 52 clipboard payload (the terminal fallback Textual uses too).
fn base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] =
        b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let first = chunk[0] as u32;
        let second = chunk.get(1).copied().unwrap_or(0) as u32;
        let third = chunk.get(2).copied().unwrap_or(0) as u32;
        let triple = (first << 16) | (second << 8) | third;
        out.push(ALPHABET[((triple >> 18) & 0x3f) as usize] as char);
        out.push(ALPHABET[((triple >> 12) & 0x3f) as usize] as char);
        out.push(if chunk.len() > 1 {
            ALPHABET[((triple >> 6) & 0x3f) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            ALPHABET[(triple & 0x3f) as usize] as char
        } else {
            '='
        });
    }
    out
}

/// Put `text` on the clipboard through OSC 52. Textual tries the platform's own tool
/// first and falls back to this; the native CLI has no clipboard dependency yet.
pub fn copy_to_clipboard(text: &str) -> io::Result<()> {
    let mut stdout = io::stdout();
    write!(stdout, "\x1b]52;c;{}\x07", base64(text.as_bytes()))?;
    stdout.flush()
}

/// Translate a Crossterm key into the app's key shape. `Ok(None)` means: not a press
/// (release/repeat) or a key the app has no opinion about.
pub fn translate_key(key: CrosstermKeyEvent) -> Option<KeyEvent> {
    if key.kind != KeyEventKind::Press {
        return None;
    }
    let code = match key.code {
        CrosstermKeyCode::Char(ch) => KeyCode::Char(ch),
        CrosstermKeyCode::Enter => KeyCode::Enter,
        CrosstermKeyCode::Esc => KeyCode::Escape,
        CrosstermKeyCode::Up => KeyCode::Up,
        CrosstermKeyCode::Down => KeyCode::Down,
        CrosstermKeyCode::Left => KeyCode::Left,
        CrosstermKeyCode::Right => KeyCode::Right,
        CrosstermKeyCode::Home => KeyCode::Home,
        CrosstermKeyCode::End => KeyCode::End,
        CrosstermKeyCode::Backspace => KeyCode::Backspace,
        CrosstermKeyCode::Delete => KeyCode::Delete,
        CrosstermKeyCode::Tab => KeyCode::Tab,
        CrosstermKeyCode::PageUp => KeyCode::PageUp,
        CrosstermKeyCode::PageDown => KeyCode::PageDown,
        CrosstermKeyCode::F(number) => KeyCode::F(number),
        _ => return None,
    };
    Some(KeyEvent {
        code,
        ctrl: key.modifiers.contains(KeyModifiers::CONTROL),
        shift: key.modifiers.contains(KeyModifiers::SHIFT),
        alt: key.modifiers.contains(KeyModifiers::ALT),
        super_key: key.modifiers.contains(KeyModifiers::SUPER),
    })
}

/// Run the app until it quits, drawing on every event.
pub fn run(app: &mut App, no_mouse: bool) -> io::Result<()> {
    let guard = TerminalGuard::enter(!no_mouse)?;
    let backend = CrosstermBackend::new(io::stdout());
    let mut terminal = Terminal::new(backend)?;
    terminal.clear()?;
    // `on_mount` may have queued `-x` startup commands.
    app.execute_effects();
    for text in app.take_copied() {
        copy_to_clipboard(&text)?;
    }

    let result = (|| -> io::Result<()> {
        loop {
            terminal.draw(|frame| crate::ui::app::render::draw_frame(app, frame))?;
            if app.quit_requested {
                break;
            }
            // A timeout exists only so the Input's cursor can blink; input itself is
            // event-driven and never polled with a sleep.
            let blink_in = Duration::from_millis(500);
            if !event::poll(blink_in)? {
                app.cursor_visible = !app.cursor_visible;
                continue;
            }
            match event::read()? {
                Event::Key(key) => {
                    if let Some(key) = translate_key(key) {
                        app.handle_key(key);
                        if app.busy {
                            // Show `running ...` before a blocking command, as the
                            // Textual worker leaves the UI painting while the EVM runs.
                            terminal.draw(|frame| crate::ui::app::render::draw_frame(app, frame))?;
                        }
                    }
                }
                Event::Resize(width, height) => app.resize(width, height),
                Event::Mouse(mouse) => match mouse.kind {
                    MouseEventKind::ScrollUp => app.wheel(mouse.column, mouse.row, false),
                    MouseEventKind::ScrollDown => app.wheel(mouse.column, mouse.row, true),
                    MouseEventKind::Down(MouseButton::Left) => {
                        app.mouse_down(mouse.column, mouse.row)
                    }
                    MouseEventKind::Up(MouseButton::Left) => {
                        app.mouse_up(mouse.column, mouse.row)
                    }
                    _ => {}
                },
                _ => {}
            }
            // Mouse selection copies on release; key commands run here too. The loop's
            // next draw shows the result.
            app.execute_effects();
            for text in app.take_copied() {
                copy_to_clipboard(&text)?;
            }
        }
        Ok(())
    })();

    app.detach();
    drop(guard);
    result
}
