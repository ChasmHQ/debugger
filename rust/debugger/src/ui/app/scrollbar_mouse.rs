//! Mouse interaction with the panes' vertical scrollbars. The hit regions follow
//! `ScrollBarRender.render_bar`: track clicks page, the thumb captures the pointer,
//! and movement uses `grabbed_position + delta * virtual_size / window_size`.

use super::{App, PANE_ORDER, pane_index, pane_metrics, pane_spec};
use crate::ui::theme::Color;

#[derive(Clone, Copy)]
pub(super) struct ScrollbarDrag {
    pub pane: usize,
    origin_y: u16,
    position: f32,
}

#[derive(Clone, Copy)]
struct Bar {
    pane: usize,
    y: u32,
    size: usize,
    virtual_size: usize,
    position: f32,
}

impl App {
    fn scrollbar_at(&self, x: u16, y: u16) -> Option<Bar> {
        if self.palette.is_some() || self.maximized {
            return None;
        }
        for id in PANE_ORDER.iter().rev() {
            let geom = pane_metrics(*id, self.pane_region(*id), self.show_lowlevel);
            let pane = self.pane(*id);
            if geom.content_width == 0 || geom.content_height == 0 || pane.virtual_height <= geom.content_height {
                continue;
            }
            if u32::from(x) == geom.content_x + geom.content_width as u32 - 1
                && u32::from(y) >= geom.content_y && u32::from(y) < geom.content_y + geom.content_height as u32 {
                return Some(Bar { pane: pane_index(*id), y: geom.content_y, size: geom.content_height,
                    virtual_size: pane.virtual_height, position: pane.scrollbar_position });
            }
        }
        None
    }

    pub(super) fn scrollbar_down(&mut self, x: u16, y: u16) -> bool {
        self.mouse_pointer = Some((x, y));
        let Some(bar) = self.scrollbar_at(x, y) else { return false };
        self.scrollbar_pressed = true;
        self.drag_anchor = None;
        self.drag_pointer = None;
        let size = bar.size as f64;
        let virtual_size = bar.virtual_size as f64;
        let thumb_size = (size * size / virtual_size).max(1.0);
        let position = (size - thumb_size) * f64::from(bar.position) / (virtual_size - size);
        let start = (position * 8.0) as usize;
        let end = start + (thumb_size * 8.0).ceil() as usize;
        let row = (u32::from(y) - bar.y) as usize;
        let is_thumb = row >= start / 8 && (row < end / 8 || (row == end / 8 && end % 8 != 0));
        if is_thumb {
            self.scrollbar_drag = Some(ScrollbarDrag { pane: bar.pane, origin_y: y, position: bar.position });
        } else {
            let pane = &self.panes[bar.pane];
            let delta = if row < start / 8 { -(bar.size as f32) } else { bar.size as f32 };
            self.scrollbar_to(bar.pane, pane.scroll_y + delta);
        }
        true
    }

    pub(super) fn scrollbar_move(&mut self, x: u16, y: u16) -> bool {
        self.mouse_pointer = Some((x, y));
        if let Some(grab) = self.scrollbar_drag {
            let id = PANE_ORDER[grab.pane];
            let geom = pane_metrics(id, self.pane_region(id), self.show_lowlevel);
            if geom.content_height > 0 {
                let delta = i32::from(y) - i32::from(grab.origin_y);
                let position = grab.position + delta as f32 * self.panes[grab.pane].virtual_height as f32 / geom.content_height as f32;
                self.scrollbar_to(grab.pane, position);
            }
            return true;
        }
        self.scrollbar_pressed
    }

    pub(super) fn scrollbar_up(&mut self, x: u16, y: u16) -> bool {
        self.mouse_pointer = Some((x, y));
        if !self.scrollbar_pressed {
            return false;
        }
        self.scrollbar_pressed = false;
        self.scrollbar_drag = None;
        // Screen posts TextSelected even when the release belongs to a scrollbar.
        self.copy_selection();
        true
    }

    fn scrollbar_to(&mut self, index: usize, position: f32) {
        let pane = &mut self.panes[index];
        let old = pane.scroll_y;
        pane.scroll_y = position.clamp(0.0, pane.max_scroll_y() as f32);
        pane.sync_scrollbar_position(old);
        // `ScrollBar.validate_position`: a granularity of 1/8 of a cell.
        pane.scrollbar_position = (pane.scrollbar_position * 8.0).trunc() / 8.0;
        if pane.scroll_y as i64 != old as i64 {
            let target = if PANE_ORDER[index] == crate::ui::layout::PaneId::Log { pane.max_scroll_y() } else { pane.anchor_target() };
            pane.user_scrolled = pane.scroll_y as usize != target;
        }
        pane.update_marker(pane_spec(PANE_ORDER[index]).anchor_hint);
    }

    pub(super) fn scrollbar_color(&self, index: usize) -> Color {
        if self.scrollbar_drag.is_some_and(|grab| grab.pane == index) {
            return self.theme.scrollbar_active;
        }
        if self.mouse_pointer.and_then(|(x, y)| self.scrollbar_at(x, y)).is_some_and(|bar| bar.pane == index) {
            return self.theme.scrollbar_hover;
        }
        self.theme.scrollbar
    }
}
