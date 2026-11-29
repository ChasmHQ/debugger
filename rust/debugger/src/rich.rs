//! Printing the way Rich's `Console.print` does to a pipe.
//!
//! The runners print through Rich in Python. With no terminal attached Rich drops the
//! colours, keeps the text and wraps it to the console width (`COLUMNS`, else 80). The
//! wrap is Rich's word wrap: a line breaks before the word that would overflow, keeps the
//! whitespace that ends the line, and splits a word longer than the width outright.

use crate::commands::values::plain as strip_markup;

/// The width Rich picks without a terminal: `COLUMNS` when set, else 80.
///
/// On Windows, when stdout is not a VT console (a pipe or file), Rich runs in
/// `legacy_windows` mode and gives up one column to avoid the cursor wrapping.
pub fn console_width() -> usize {
    let columns = std::env::var("COLUMNS").ok().filter(|value| !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit())).and_then(|value| value.parse().ok());
    let width: usize = columns.filter(|width: &usize| *width > 0).unwrap_or(80);
    if legacy_windows() { width.saturating_sub(1) } else { width }
}

/// Rich's `detect_legacy_windows`: Windows without a virtual-terminal console on stdout.
fn legacy_windows() -> bool {
    cfg!(windows) && !std::io::IsTerminal::is_terminal(&std::io::stdout())
}

/// Python's text-mode stdout on Windows turns every newline into CRLF.
pub fn line_ending() -> &'static str {
    if cfg!(windows) { "\r\n" } else { "\n" }
}

/// Write already-rendered text with the platform's text-mode line endings.
pub fn write_text(text: &str) {
    let mut out = std::io::stdout().lock();
    let _ = std::io::Write::write_all(&mut out, text.replace('\n', line_ending()).as_bytes());
}

/// Rich's markup rendered as plain text and wrapped to `width`, one string per line.
pub fn render(markup: &str, width: usize) -> String {
    render_plain(&strip_markup(markup), width)
}

/// Rich drops these control characters before it lays text out (BEL, BS, VT, FF, CR).
/// It matters for sources with CRLF line endings: the `\r` never reaches the output.
fn strip_control(text: &str) -> String {
    text.chars().filter(|character| !matches!(character, '\u{07}' | '\u{08}' | '\u{0b}' | '\u{0c}' | '\r')).collect()
}

/// Already-plain text (markup stripped elsewhere) wrapped as Rich wraps it.
pub fn render_plain(text: &str, width: usize) -> String {
    let text = strip_control(text);
    let mut out = String::new();
    for line in text.split('\n') {
        for wrapped in wrap_line(&expand_tabs(line), width) {
            out.push_str(&wrapped);
            out.push('\n');
        }
    }
    out
}

/// Print `markup` as Rich does to a pipe.
pub fn print(markup: &str) {
    write_text(&render(markup, console_width()));
}

/// Tabs to the next multiple of 8, as Rich expands them.
fn expand_tabs(line: &str) -> String {
    let mut out = String::new();
    let mut column = 0;
    for character in line.chars() {
        if character == '\t' {
            let spaces = 8 - column % 8;
            out.extend(std::iter::repeat_n(' ', spaces));
            column += spaces;
        } else {
            out.push(character);
            column += 1;
        }
    }
    out
}

/// Split a line into words, each carrying the whitespace that follows it.
fn words(line: &str) -> Vec<String> {
    let mut words = Vec::new();
    let mut current = String::new();
    let mut in_space = false;
    for character in line.chars() {
        if character == ' ' {
            in_space = true;
            current.push(character);
        } else {
            if in_space {
                words.push(std::mem::take(&mut current));
                in_space = false;
            }
            current.push(character);
        }
    }
    if !current.is_empty() {
        words.push(current);
    }
    words
}

fn wrap_line(line: &str, width: usize) -> Vec<String> {
    if line.chars().count() <= width {
        return vec![line.to_string()];
    }
    let mut lines: Vec<String> = Vec::new();
    let mut current = String::new();
    for word in words(line) {
        let length = current.chars().count();
        let body = word.trim_end_matches(' ');
        if length + body.chars().count() <= width || current.is_empty() {
            if current.is_empty() && body.chars().count() > width {
                // A word longer than the width is cut into width-sized pieces.
                let characters: Vec<char> = word.chars().collect();
                let mut chunks = characters.chunks(width).map(|chunk| chunk.iter().collect::<String>()).collect::<Vec<_>>();
                let last = chunks.pop().unwrap_or_default();
                lines.extend(chunks);
                current = last;
                continue;
            }
            current.push_str(&word);
            // Trailing spaces past the width are dropped, as Rich crops them.
            if current.chars().count() > width {
                current = current.chars().take(width).collect();
            }
        } else {
            lines.push(std::mem::take(&mut current));
            current = word.clone();
            if body.chars().count() > width {
                let characters: Vec<char> = word.chars().collect();
                let mut chunks = characters.chunks(width).map(|chunk| chunk.iter().collect::<String>()).collect::<Vec<_>>();
                let last = chunks.pop().unwrap_or_default();
                lines.extend(chunks);
                current = last;
            } else if current.chars().count() > width {
                current = current.chars().take(width).collect();
            }
        }
    }
    if !current.is_empty() {
        lines.push(current);
    }
    lines
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wraps_like_rich_to_a_pipe() {
        let cases = [
            ("a  b   c d e f g h i j k l m n o p", "a  b   c d e f g h i\nj k l m n o p\n"),
            ("word    spaced      out    here    again   x", "word    spaced      \nout    here    again\nx\n"),
            ("  lead space words go here and here", "  lead space words \ngo here and here\n"),
            ("ab\tcd ef gh ij kl mn op qr", "ab      cd ef gh ij \nkl mn op qr\n"),
            ("xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "xxxxxxxxxxxxxxxxxxxx\nxxxxxxxxxxxxxxxxxxxx\nxxxxx\n"),
            ("short", "short\n"),
        ];
        for (input, expected) in cases {
            assert_eq!(render(input, 20), expected, "{input:?}");
        }
    }

    #[test]
    fn wraps_a_long_word_after_text_like_rich() {
        let text = "[bold red]compile failed:[/bold red] alpha beta gamma delta epsilon zeta eta theta iota supercalifragilisticexpialidocious end\n  second line here ok";
        assert_eq!(render(text, 20), "compile failed: \nalpha beta gamma \ndelta epsilon zeta \neta theta iota \nsupercalifragilistic\nexpialidocious end\n  second line here \nok\n");
        assert_eq!(render(text, 30), "compile failed: alpha beta \ngamma delta epsilon zeta eta \ntheta iota \nsupercalifragilisticexpialidoc\nious end\n  second line here ok\n");
    }
}
