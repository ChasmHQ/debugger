//! Session capabilities the command layer needs that `evm.rs` does not expose.
//!
//! Kept apart so the ported session core stays untouched by the command work: the
//! restart state reset (`reset`/`run` drive the new target through a
//! `RestartFactory`, which calls this to reproduce Python's `RevmDebugSession.restart`).

use crate::session::policy::StepMode;

use super::LiveSession;

impl LiveSession {
    /// Python's `restart` state reset, everything except starting the new target.
    ///
    /// The engine and chain stay (Python only replaces the chain for a fork or a
    /// `fresh_chain` target); the pause, mode, gas profile, frames, deployment records,
    /// watchpoint cursor and provenance records are dropped exactly as the reference
    /// drops them. The `provenance` enabled flag survives, as Python's `clear` leaves it.
    ///
    /// Python also resets `estimations` and clears `experiment_result` here; both are
    /// fork-only pieces that are not ported into `LiveSession`.
    pub fn restart_state(&mut self, stop_at_start: bool) {
        self.paused = false;
        self.armed = true;
        self.policy.armed = true;
        self.finished = None;
        self.last_snapshot = None;
        self.last_revert = None;
        self.gas_by_line.clear();
        self.gas_by_opcode.clear();
        self.last_gas_used = 0;
        self.provenance.clear();
        self.provenance_last = None;
        self.policy.mode = StepMode::Run;
        self.policy.mode_depth = 0;
        self.policy.mode_internal = 0;
        self.policy.mode_key = None;
        self.policy.mode_target_pc = None;
        self.policy.pending_count = 1;
        self.policy.opening_stop_pending = stop_at_start;
        self.policy.restart_opening = stop_at_start;
        self.policy.raw_entry_pending = false;
        self.diverged = false;
        self.pending_watches.clear();
        let numbers: Vec<u64> = self.breakpoints.watchpoints().keys().copied().collect();
        for number in numbers {
            if let Some(watchpoint) = self.breakpoints.watchpoint_mut(number) {
                watchpoint.initialised = false;
                watchpoint.old_value = None;
            }
        }
        self.frames.clear();
        self.frame_codes.clear();
        self.last_raw = None;
        self.raw_snapshot = None;
        self.last_core = None;
    }

    /// Python's `detach`: let a paused program run to completion, ignoring the pauses.
    pub fn detach(&mut self) {
        while self.paused {
            if self.run(StepMode::Run, 1, None).is_err() {
                break;
            }
        }
    }
}
