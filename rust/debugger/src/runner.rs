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
        "compile" => cmd_compile(parsed),
        other => {
            let _ = writeln!(std::io::stderr(), "chasm-native: `{other}` is not available in the native build yet");
            2
        }
    }
}

/// `cmd_compile`: compile a directory or file and report what was found.
///
/// The native build never installs a library and never writes the build cache or the
/// forge-shaped artifacts: it behaves as `--no-install --no-cache` whatever was passed.
pub fn cmd_compile(parsed: &Parsed) -> i32 {
    use crate::rich::print;
    let argument = parsed.positionals.first().cloned().unwrap_or_default();
    let target = crate::foundry::absolute(std::path::Path::new(&argument));
    if !target.exists() {
        print(&format!("[bold red]no such path:[/bold red] {argument}"));
        return 1;
    }
    let base = if target.is_dir() { target.clone() } else { target.parent().map(std::path::Path::to_path_buf).unwrap_or_else(|| target.clone()) };
    let prepared = crate::foundry::prepare_project(&base);
    let root = prepared.root.clone();
    let source_dirs = (target.is_dir() && base != root).then(|| vec![base.clone()]);
    let target_file = (!target.is_dir()).then_some(target.as_path());
    let solc = parsed.value("solc").map(String::as_str);
    let project = match crate::foundry::compile_foundry_project(&root, target_file, source_dirs.as_deref(), solc, false) {
        Ok(project) => project,
        Err(error) => {
            print(&format!("[bold red]compile failed:[/bold red] {}", error.message));
            return 1;
        }
    };
    print(&format!("[green]solc {}[/green], optimizer off", project.solc_version));
    // Python's dicts keep solc's source order; the id is that order.
    let mut sources: Vec<&crate::artifact::SourceFile> = project.sources.values().collect();
    sources.sort_by_key(|source| source.file_id);
    let mut in_insertion = sources.clone();
    in_insertion.sort_by_key(|source| insertion_rank(&project, &source.key));
    for source in in_insertion {
        print(&format!("  [cyan]{}[/cyan] [dim]id={} lines={}[/dim]", source.key, source.file_id, splitlines(&source.text)));
    }
    for (name, artifact) in artifacts_in_solc_order(&project) {
        let has_map = if artifact.deployed_source_map.is_empty() { "[red]NO[/red]" } else { "yes" };
        let layout = artifact.storage_layout.get("storage").and_then(serde_json::Value::as_array).map(Vec::len).unwrap_or(0);
        print(&format!(
            "  [bold]{name}[/bold] runtime={}B source-map={has_map} state-vars={layout} fns={}",
            artifact.deployed_bytecode.len(),
            artifact.method_identifiers.len()
        ));
    }
    let _ = sources;
    0
}

/// Python's `len(text.splitlines())`.
fn splitlines(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    let mut count = 0;
    let mut chars = text.chars().peekable();
    let mut pending = false;
    while let Some(character) = chars.next() {
        pending = true;
        match character {
            '\r' => {
                if chars.peek() == Some(&'\n') {
                    chars.next();
                }
                count += 1;
                pending = false;
            }
            '\n' | '\u{0b}' | '\u{0c}' | '\u{1c}' | '\u{1d}' | '\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}' => {
                count += 1;
                pending = false;
            }
            _ => {}
        }
    }
    count + usize::from(pending)
}

/// Where a source sits in Python's dict: the project's own files in walk order, then the
/// library files the import closure added.
fn insertion_rank(project: &crate::artifact::Project, key: &str) -> (usize, String) {
    let is_library = project.remappings.iter().any(|entry| entry.split_once('=').is_some_and(|(_, target)| key.starts_with(target.trim_start_matches("./"))));
    (usize::from(is_library), key.to_string())
}

/// solc emits `contracts` keyed by source and then by name, both sorted.
fn artifacts_in_solc_order(project: &crate::artifact::Project) -> Vec<(String, &crate::artifact::Artifact)> {
    project.artifacts.iter().map(|(name, artifact)| (name.clone(), artifact)).collect()
}

/// `cmd_doctor`: print what was found, and fail if none of it can compile.
pub fn cmd_doctor() -> i32 {
    let lines = crate::doctor::report();
    // Python prints with `print`, whose text-mode stdout ends lines in CRLF on Windows.
    crate::rich::write_text(&format!("{}\n", crate::doctor::render(&lines)));
    if crate::doctor::ok(&lines) { 0 } else { 1 }
}
