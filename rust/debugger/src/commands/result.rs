//! What every command hands back.
//!
//! Ported from `src/chasm_debugger/commands/result.py`. The Python dataclass stores
//! the resume outcome untyped in `event: Any`; the closest Rust shape is an opaque
//! boxed `Any`, so a handler can carry a `Paused`/`Finished` from the session layer
//! without this module deciding what those are yet. All other fields are the same
//! values with the same defaults.

use std::any::Any;
use std::fmt;

/// A resume outcome travelling on a [`CommandResult`].
///
/// Python's `event` is `Any`: `Paused` or `Finished` from `chasm_debugger.session.events`,
/// or `None`. The session port will own those concrete types; keeping the box makes
/// this module independent of it, as the Python dataclass is.
pub type CommandEvent = Box<dyn Any + Send>;

/// The result of one prompt command.
#[derive(Default)]
pub struct CommandResult {
    pub lines: Vec<String>,
    /// A short, transient message: the TUI raises it as a toast rather than adding it
    /// to the transcript, since "copied 20 characters" is feedback, not output worth
    /// keeping.
    pub notice: Option<String>,
    pub error: Option<String>,
    pub resumed: bool,
    pub quit: bool,
    pub event: Option<CommandEvent>,
    /// The command wrote to the live VM (storage, memory, the stack, a local, a
    /// cheatcode). `execute` re-reads the snapshot afterwards so the panes show the
    /// write immediately.
    pub mutated: bool,
}

impl CommandResult {
    pub fn new() -> Self {
        Self::default()
    }

    /// Append one output line, as Python's `add` does.
    ///
    /// Python returns `self` so `CommandResult().add("...")` reads as one expression.
    /// Rust cannot return a reference to a temporary, so this returns `&mut Self`
    /// instead: `let mut result = CommandResult::new(); result.add("..."); result`.
    pub fn add(&mut self, text: impl Into<String>) -> &mut Self {
        self.lines.push(text.into());
        self
    }

    /// True when no error was reported.
    pub fn ok(&self) -> bool {
        self.error.is_none()
    }
}

impl fmt::Debug for CommandResult {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("CommandResult")
            .field("lines", &self.lines)
            .field("notice", &self.notice)
            .field("error", &self.error)
            .field("resumed", &self.resumed)
            .field("quit", &self.quit)
            .field("event", &self.event.as_ref().map(|_| "<event>"))
            .field("mutated", &self.mutated)
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn defaults_match_the_python_dataclass() {
        let result = CommandResult::new();
        assert!(result.lines.is_empty());
        assert_eq!(result.notice, None);
        assert_eq!(result.error, None);
        assert!(!result.resumed);
        assert!(!result.quit);
        assert!(result.event.is_none());
        assert!(!result.mutated);
        assert!(result.ok());
    }

    #[test]
    fn add_appends_in_order_and_ok_tracks_error() {
        let mut result = CommandResult::new();
        result.add("first").add("second");
        assert_eq!(result.lines, ["first", "second"]);
        assert!(result.ok());
        result.error = Some("boom".into());
        assert!(!result.ok());
    }
}
