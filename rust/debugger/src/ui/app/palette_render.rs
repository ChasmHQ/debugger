use super::{paint_scrollbar, put, wrap_content, Buffer, Color, Style, TextContent};
use crate::ui::app::PaletteState;

fn row(buf: &mut Buffer, y: i32, ch: char, style: &Style) {
    for x in 0..buf.area.width {
        put(buf, x.into(), y, ch, style);
    }
}

pub(super) fn draw(palette: &PaletteState, buf: &mut Buffer) {
    let w = i32::from(buf.area.width);
    // A true-colour theme gives the frame, the input and the options their own colours;
    // the ANSI themes keep Textual's literal black and green.
    let rgb = super::theme().rgb;
    let back = rgb.map(|t| t.palette_input_bg);
    let colour = |ansi: Color, role: Option<Color>| Style { fg: Some(role.unwrap_or(ansi)), bg: back, ..Style::new() };
    let black = colour(Color::Rgb(0, 0, 0), rgb.map(|t| t.palette_frame));
    let top_rule = colour(Color::Rgb(0, 0, 0), rgb.map(|t| t.palette_rule_top));
    let bottom_rule = colour(Color::Rgb(0, 0, 0), rgb.map(|t| t.palette_rule_bottom));
    let icon = colour(Color::Rgb(0, 0, 0), rgb.map(|t| t.palette_icon));
    let green = colour(Color::Rgb(0, 255, 0), None);
    let plain = Style { bg: back, ..Style::new() };
    let text = Style { fg: rgb.map(|t| t.palette_option_fg), ..plain.clone() };
    row(buf, 3, '▔', &top_rule);
    for y in 4..=6 {
        row(buf, y, ' ', &green);
        put(buf, 0, y, ' ', &black);
        put(buf, w - 1, y, ' ', &black);
        put(buf, 1, y, ' ', &plain);
        for x in 2..4 {
            put(
                buf,
                x,
                y,
                if x == 2 && y == 5 { '🔎' } else { ' ' },
                if y == 4 { &plain } else { &icon },
            );
        }
    }
    for x in 5..w - 2 {
        put(buf, x, 5, ' ', &text);
    }
    let placeholder = palette.query.is_empty();
    let prompt = if palette.kind == crate::ui::app::PaletteKind::Themes { "Search for themes…" } else { "Search for commands…" };
    let input = if placeholder {
        prompt
    } else {
        &palette.query
    };
    let mut x = 5;
    for (i, ch) in input.chars().chain((!placeholder).then_some(' ')).enumerate() {
        if x >= w - 2 {
            break;
        }
        let mut style = match (rgb, placeholder) {
            (Some(t), true) => Style { fg: Some(t.palette_placeholder), ..plain.clone() },
            _ => Style { dim: placeholder, ..text.clone() },
        };
        if i == palette.cursor {
            style = match rgb {
                Some(t) => Style { fg: Some(t.cursor_fg), bg: Some(t.cursor_bg), ..Style::new() },
                None => super::layer(&style, &super::cursor_style()),
            };
        }
        put(buf, x, 5, ch, &style);
        x += super::char_cell_width(ch) as i32;
    }
    if !palette.list_visible {
        row(buf, 7, '▁', &bottom_rule);
        return;
    }
    row(buf, 7, ' ', &green);
    let max_lines = ((buf.area.height as usize * 7 / 10).saturating_sub(2)).max(1);
    let wrap = |width: i32| {
        palette
            .options
            .iter()
            .map(|o| {
                // A theme hit has no help line.
                if o.disabled || o.help.is_empty() {
                    vec![]
                } else {
                    wrap_content(&TextContent::from_plain(o.help), width.max(1) as usize)
                }
            })
            .collect::<Vec<_>>()
    };
    let mut help = wrap(w - 4);
    let line_count = |help: &[Vec<TextContent>]| help.iter().map(|h| 1 + h.len()).sum::<usize>();
    let scrollbar = line_count(&help) > max_lines;
    if scrollbar {
        help = wrap(w - 6);
    }
    let total = line_count(&help);
    let selected_end: usize = palette.highlighted.map_or(0, |i| line_count(&help[..=i]));
    let scroll = selected_end.saturating_sub(max_lines);
    let mut y = 8 - scroll as i32;
    for (i, (option, help)) in palette.options.iter().zip(help).enumerate() {
        let selected = palette.highlighted == Some(i);
        let style = match rgb {
            Some(_) if selected => Style { bold: true, fg: Some(super::theme().block_cursor_fg), bg: Some(super::theme().block_cursor_bg), ..Style::new() },
            Some(t) => Style { bold: true, fg: Some(t.palette_option_fg), bg: Some(t.palette_option_bg), ..Style::new() },
            None => Style {
                bold: true,
                fg: selected.then_some(super::theme().block_cursor_fg),
                bg: selected.then_some(super::theme().block_cursor_bg),
                ..Style::new()
            },
        };
        let help_style = match rgb {
            Some(t) => Style { fg: Some(if selected { t.palette_selected_help } else { t.palette_help }), ..style.clone() },
            None => Style { dim: true, ..style.clone() },
        };
        if y >= 8 && y < 8 + max_lines as i32 {
            row(buf, y, ' ', &style);
            if option.disabled {
                let message = "No matches found";
                for (i, ch) in message.chars().enumerate() {
                    put(
                        buf,
                        (w - message.len() as i32) / 2 + i as i32,
                        y,
                        ch,
                        &text,
                    );
                }
            } else {
                for (j, ch) in option.text.chars().enumerate() {
                    put(
                        buf,
                        2 + j as i32,
                        y,
                        ch,
                        &Style {
                            underline: option.matches.contains(&j),
                            ..style.clone()
                        },
                    );
                }
            }
        }
        y += 1;
        for line in help {
            if y >= 8 && y < 8 + max_lines as i32 {
                row(buf, y, ' ', &style);
                let dim = Style {
                    bold: false,
                    ..help_style.clone()
                };
                for (j, ch) in line.plain().trim_end().chars().enumerate() {
                    put(buf, 2 + j as i32, y, ch, &dim);
                }
            }
            y += 1;
        }
    }
    if scrollbar {
        for x in w.saturating_sub(2).max(0)..w {
            paint_scrollbar(buf, x as u32, 8, max_lines, total, max_lines, scroll as f32);
        }
    }
    row(buf, 8 + total.min(max_lines) as i32, '▁', &bottom_rule);
}
