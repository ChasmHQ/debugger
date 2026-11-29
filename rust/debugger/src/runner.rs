//! What each subcommand does once `cli.rs` has parsed it.
//!
//! Ported from the `cmd_*` functions in `src/chasm_debugger/cli.py`. Exit codes and the
//! lines printed are Python's; the subcommands that need the driver and protocol layers
//! name the native binary that serves them.

use std::io::Write;

use crate::cli::{ParsedLine, Parsed, parse};

/// Run one command line and return the process exit code.
pub fn main(argv: &[String]) -> i32 {
    match parse(argv) {
        Ok(ParsedLine::Help(text)) => {
            print!("{text}");
            0
        }
        Ok(ParsedLine::Run(parsed)) => dispatch(&parsed),
        Err(error) => {
            eprint!("{}", error.stderr());
            error.exit
        }
    }
}

fn dispatch(parsed: &Parsed) -> i32 {
    match parsed.command.as_str() {
        "doctor" => cmd_doctor(),
        other => {
            let _ = writeln!(std::io::stderr(), "chasm-native: `{other}` is not available in the native build yet");
            2
        }
    }
}

/// `cmd_doctor`: print what was found, and fail if none of it can compile.
pub fn cmd_doctor() -> i32 {
    let lines = crate::doctor::report();
    println!("{}", crate::doctor::render(&lines));
    if crate::doctor::ok(&lines) { 0 } else { 1 }
}
