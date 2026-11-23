//! The live session: drive the REVM engine, apply the stop policy, and expose the pause
//! the commands and frontends read.
//!
//! Ported from `RevmDebugSession._drive_transaction` and `_snapshot_from_raw` in
//! `src/chasm_debugger/session/revm.py`. The engine is the same `DebugEngine` the
//! Python binding wraps; the behaviour above it (when to surface a stop, frames, source
//! attribution, backtrace, locals) is what this module adds.

use std::collections::{BTreeMap, HashMap};
use std::time::Duration;

use chasm_revm_core::{
    AccountSpec, ChainConfig, DebugEngine, DebugEvent, Finished as CoreFinished, Snapshot as CoreSnapshot, StateCommand,
};
use revm::primitives::{Address, Bytes, U256};

use crate::artifact::Project;
use crate::breakpoints::BreakpointSet;
use crate::code::CodeIndex;
use crate::frames::{FunctionIndex, FunctionInfo};
use crate::locals::index::LocalsIndex;
use crate::locals::values::LocalValue;
use crate::mapping::LineIndex;
use crate::session::frames::{BacktraceRow, EvmFrameState, FrameInput, RawStep, advance_internal, breakpoint_hits, build_backtrace, is_dispatcher, reconcile_internal, sync_frames};
use crate::session::framelocals::read_frame_locals;
use crate::session::policy::{PolicySnapshot, StepMode, StopPolicy};

/// One pause, in the shape the command layer and frontends read.
#[derive(Clone, Debug)]
pub struct SnapshotView {
    pub step: u64,
    pub pc: usize,
    pub opcode: u8,
    pub mnemonic: String,
    pub depth: usize,
    pub gas_remaining: u64,
    pub gas_used: u64,
    pub gas_limit: u64,
    pub gas_refund: i64,

    pub address: Address,
    pub code_address: Address,
    pub sender: Address,
    pub origin: Address,
    pub value: U256,
    pub calldata: Vec<u8>,
    pub is_static: bool,

    /// Top of stack first, as the engine and the Python snapshot report it.
    pub stack: Vec<U256>,
    pub memory_size: usize,
    pub memory: Vec<u8>,

    pub contract_name: Option<String>,
    pub source_key: Option<String>,
    pub file_id: i64,
    pub line: usize,
    pub col: i64,
    pub end_line: usize,
    pub jump: String,
    pub function: Option<FunctionInfo>,

    pub backtrace: Vec<BacktraceRow>,
    pub locals: Vec<LocalValue>,
    pub stop_reason: String,
    pub hit_breakpoints: Vec<u64>,
    pub internal_len: usize,
    pub annotation: String,
}

impl SnapshotView {
    pub fn has_source(&self) -> bool {
        self.line > 0 && self.source_key.is_some()
    }
}

pub enum SessionEvent {
    Paused(Box<SnapshotView>),
    Finished(CoreFinished),
}

/// A live debugging session over one compiled project.
pub struct LiveSession {
    engine: DebugEngine,
    project: Project,
    functions: FunctionIndex,
    locals: LocalsIndex,
    code: CodeIndex,
    pub breakpoints: BreakpointSet,
    policy: StopPolicy,
    frames: Vec<EvmFrameState>,
    last_raw: Option<RawStep>,
    pub last_snapshot: Option<SnapshotView>,
    pub armed: bool,
    pub stop_on_revert: bool,
    pub finished: Option<CoreFinished>,
    pub last_revert: Option<String>,
    pub gas_by_line: BTreeMap<(i64, usize), u64>,
    pub gas_by_opcode: BTreeMap<String, u64>,
    last_gas_used: u64,
    /// The engine is paused and waiting for a resume command.
    paused: bool,
}

impl LiveSession {
    /// Build a session for `project` on a fresh chain seeded with `accounts`.
    pub fn new(project: Project, accounts: Vec<AccountSpec>, stop_at_start: bool) -> Self {
        let line_indexes: HashMap<i64, LineIndex> = project.sources.values().filter(|source| source.file_id >= 0).map(|source| (source.file_id, LineIndex::new(&source.text))).collect();
        let functions = FunctionIndex::new(&project.asts);
        let locals = LocalsIndex::new(&project.asts);
        let code = CodeIndex::new(project.clone(), line_indexes);
        let engine = DebugEngine::new(ChainConfig { accounts, breakpoints: Vec::new() });
        Self {
            engine,
            project,
            functions,
            locals,
            code,
            breakpoints: BreakpointSet::new(),
            policy: StopPolicy::new(stop_at_start),
            frames: Vec::new(),
            last_raw: None,
            last_snapshot: None,
            armed: false,
            stop_on_revert: true,
            finished: None,
            last_revert: None,
            gas_by_line: BTreeMap::new(),
            gas_by_opcode: BTreeMap::new(),
            last_gas_used: 0,
            paused: false,
        }
    }

    /// Run a transaction on the engine. Breakpoints for the opening stop are installed
    /// first, because the engine starts executing as soon as the transaction is queued.
    pub fn transact(&mut self, transaction: chasm_revm_core::TransactionRequest) -> Result<(), String> {
        self.policy.raw_entry_pending = false;
        self.paused = false;
        self.armed = true;
        self.policy.armed = true;
        self.sync_engine_breakpoints()?;
        self.engine.transact(transaction).map_err(|error| error.to_string())
    }

    /// The engine-level breakpoints Python's `_sync_breakpoints` installs: opening
    /// stops land on every source-mapped pc, then declaration pcs and internal-call
    /// jump pcs keep their breakpoint reason while stepping, plus the user's own
    /// pc/opcode breakpoints.
    fn sync_engine_breakpoints(&mut self) -> Result<(), String> {
        let opening = self.policy.opening_stop_pending;
        let artifacts: Vec<(Vec<u8>, Vec<u8>, String, String)> = self
            .project
            .artifacts
            .values()
            .map(|artifact| (artifact.bytecode.clone(), artifact.deployed_bytecode.clone(), artifact.source_map.clone(), artifact.deployed_source_map.clone()))
            .collect();
        let mut points = Vec::new();
        if opening {
            points.push(chasm_revm_core::Breakpoint::at_any_address(0));
        }
        for (bytecode, deployed, source_map, deployed_source_map) in artifacts {
            for (code, map_text, is_create) in [(bytecode, source_map, true), (deployed, deployed_source_map, false)] {
                if code.is_empty() {
                    continue;
                }
                let map = self.code.pcmap_from_map(&code, Some(&map_text), is_create);
                if let Some(map) = &map {
                    if opening {
                        for pc in map.pcs() {
                            if map.at(*pc).is_some_and(|location| !location.is_generated()) {
                                points.push(chasm_revm_core::Breakpoint::at_any_address(*pc));
                            }
                        }
                    }
                    points.extend(map.pcs().iter().filter(|pc| map.at(**pc).is_some_and(|location| matches!(location.jump(), "i" | "o"))).map(|pc| chasm_revm_core::Breakpoint::at_any_address(*pc)));
                }
                let declarations = self.code.declarations_shared(&code, map.as_deref(), is_create, &self.locals);
                points.extend(declarations.keys().map(|pc| chasm_revm_core::Breakpoint::at_any_address(*pc)));
            }
        }
        points.extend(
            self.breakpoints
                .breakpoints()
                .values()
                .filter(|breakpoint| breakpoint.enabled)
                .flat_map(|breakpoint| breakpoint.pcs.iter().copied())
                .map(chasm_revm_core::Breakpoint::at_any_address),
        );
        self.engine.set_breakpoints(points).map(|_| ()).map_err(|error| error.to_string())
    }

    /// Continue in `mode` until a pause should be shown, or the transaction ends.
    pub fn run(&mut self, mode: StepMode, count: i64, target_pc: Option<usize>) -> Result<SessionEvent, String> {
        match &self.last_snapshot {
            Some(last) => self.policy.set_mode(mode, last.depth, last.internal_len, last.has_source(), last.file_id, last.line, target_pc, count),
            None => {
                self.policy.mode = mode;
                self.policy.mode_depth = 0;
                self.policy.mode_internal = 0;
                self.policy.mode_key = None;
                self.policy.mode_target_pc = target_pc;
                self.policy.pending_count = count;
            }
        }
        // A pause from a previous call is still waiting for its resume command. The
        // opening stop's whole-source breakpoint set is retired once it has fired;
        // stepping drives every later pause.
        if self.paused {
            self.sync_engine_breakpoints()?;
            self.resume_engine()?;
            self.paused = false;
        }
        loop {
            match self.engine.wait(Duration::from_secs(30)).map_err(|error| error.to_string())? {
                DebugEvent::Paused(raw) => {
                    self.paused = true;
                    let reason = pause_reason(&raw);
                    let (view, hits, dispatcher) = self.build_view(&raw, reason, String::new());
                    let policy_snapshot = PolicySnapshot {
                        stop_reason: view.stop_reason.clone(),
                        has_source: view.has_source(),
                        file_id: view.file_id,
                        line: view.line,
                        depth: view.depth,
                        pc: view.pc,
                        mnemonic: view.mnemonic.clone(),
                    };
                    // Python decides on the engine's reason (`raw["reason"]`), not the snapshot's.
                    let surface = self.policy.should_surface(reason, &policy_snapshot, &hits, !self.breakpoints.is_empty(), dispatcher, view.internal_len);
                    self.last_raw = Some(raw_step(&raw));
                    if surface {
                        let mut view = view;
                        // A step that ends a `finish` reports why it stopped.
                        if view.stop_reason == "step" && self.policy.mode == StepMode::Finish {
                            view.stop_reason = "finish".to_string();
                        }
                        self.policy.opening_stop_pending = false;
                        self.policy.restart_opening = false;
                        self.last_snapshot = Some(view.clone());
                        return Ok(SessionEvent::Paused(Box::new(view)));
                    }
                    self.resume_engine()?;
                    self.paused = false;
                }
                DebugEvent::HostCall(_) => {
                    // Cheatcodes and console are not wired yet; refuse the call so a
                    // contract that needs them fails the same way an unknown host does.
                    self.engine.respond_host(Bytes::new(), true).map_err(|error| error.to_string())?;
                }
                DebugEvent::Finished(finished) => {
                    self.paused = false;
                    self.armed = false;
                    self.policy.armed = false;
                    self.finished = Some(finished.clone());
                    return Ok(SessionEvent::Finished(finished));
                }
                DebugEvent::Failed(error) => return Err(error),
            }
        }
    }

    /// Run mode resumes on engine breakpoints; every other mode steps one instruction.
    fn resume_engine(&mut self) -> Result<(), String> {
        if self.policy.mode == StepMode::Run {
            self.engine.resume().map_err(|error| error.to_string())
        } else {
            self.engine.step(1).map_err(|error| error.to_string())
        }
    }

    /// Build the pause view, applying frame transitions and breakpoint matching.
    fn build_view(&mut self, raw: &CoreSnapshot, stop_reason: &str, annotation: String) -> (SnapshotView, Vec<u64>, bool) {
        let raw_step = raw_step(raw);
        self.record_gas(raw);
        advance_internal(&mut self.frames, self.last_raw.as_ref(), &raw_step, &self.functions, &self.locals);
        let contexts: Vec<FrameInput> = raw
            .frames
            .iter()
            .map(|frame| FrameInput {
                depth: frame.depth,
                kind: frame_kind(frame.kind).to_string(),
                address: frame.address,
                code_address: frame.code_address,
                caller: frame.caller,
                value: frame.value,
                calldata: frame.calldata.to_vec(),
                is_static: frame.is_static,
                pc: frame.pc,
                code: frame.code.to_vec(),
            })
            .collect();
        self.frames = sync_frames(std::mem::take(&mut self.frames), &contexts, raw.stack.len(), &mut self.code, &self.locals, &self.functions);
        let Some(last) = self.frames.last_mut() else {
            return (empty_view(raw, stop_reason), Vec::new(), false);
        };
        reconcile_internal(last, raw.pc, &self.functions);
        let frame = last.clone();
        let location = frame.location(raw.pc).cloned();
        let hits = breakpoint_hits(
            &mut self.breakpoints,
            raw.pc,
            &raw.mnemonic,
            location.as_ref().map(|location| location.file_id).unwrap_or(-1),
            location.as_ref().map(|location| location.line).unwrap_or(0),
            frame.artifact_name.as_deref(),
            None,
        );
        let source_key = location.as_ref().and_then(|location| self.project.source_by_id(location.file_id)).map(|source| source.key.clone());
        let function = location.as_ref().and_then(|location| self.functions.at_location(Some(location))).cloned();
        let backtrace = build_backtrace(&self.frames, &self.functions);
        let memory = raw.memory.to_vec();
        let reader = |offset: usize, size: usize| -> Vec<u8> {
            let end = offset.saturating_add(size).min(memory.len());
            if offset >= memory.len() { Vec::new() } else { memory[offset..end].to_vec() }
        };
        let locals = read_frame_locals(&self.locals, &frame.frame_view(), &raw.stack, raw.pc + 1, &reader, None, None);
        let view = SnapshotView {
            step: raw.step,
            pc: raw.pc,
            opcode: raw.opcode,
            mnemonic: raw.mnemonic.clone(),
            depth: raw.depth,
            gas_remaining: raw.gas_remaining,
            gas_used: raw.gas_used,
            gas_limit: raw.gas_limit,
            gas_refund: raw.gas_refund,
            address: raw.address,
            code_address: raw.code_address,
            sender: raw.caller,
            origin: raw.origin,
            value: raw.value,
            calldata: raw.calldata.to_vec(),
            is_static: raw.is_static,
            stack: raw.stack.clone(),
            memory_size: raw.memory_size,
            memory,
            contract_name: frame.artifact_name.clone(),
            source_key,
            file_id: location.as_ref().map(|location| location.file_id).unwrap_or(-1),
            line: location.as_ref().filter(|location| !location.is_generated()).map(|location| location.line).unwrap_or(0),
            col: location.as_ref().filter(|location| !location.is_generated()).map(|location| location.col).unwrap_or(0),
            end_line: location.as_ref().filter(|location| !location.is_generated()).map(|location| location.end_line).unwrap_or(0),
            jump: location.as_ref().map(|location| location.jump().to_string()).unwrap_or_else(|| "-".to_string()),
            function,
            backtrace,
            locals,
            // Python reports a failing instruction as "error" whatever the caller passed.
            stop_reason: if matches!(raw.reason, chasm_revm_core::PauseReason::OutOfGas | chasm_revm_core::PauseReason::Revert) {
                "error".to_string()
            } else {
                stop_reason.to_string()
            },
            hit_breakpoints: hits.clone(),
            internal_len: frame.internal.len(),
            annotation: if !annotation.is_empty() {
                annotation
            } else {
                match raw.reason {
                    chasm_revm_core::PauseReason::OutOfGas => "OutOfGas: out of gas; `set $gas = N` then `c` retries this instruction".to_string(),
                    chasm_revm_core::PauseReason::Revert => {
                        let offset = raw.stack.first().and_then(|word| usize::try_from(*word).ok()).unwrap_or(0);
                        let size = raw.stack.get(1).and_then(|word| usize::try_from(*word).ok()).unwrap_or(0);
                        let end = offset.saturating_add(size).min(raw.memory.len());
                        let output = if offset < raw.memory.len() { &raw.memory[offset..end] } else { &[][..] };
                        let abi = self.project.artifacts.values().find(|artifact| Some(&artifact.name) == frame.artifact_name.as_ref()).map(|artifact| artifact.abi.as_slice());
                        let decoded = crate::decode::decode_revert(output, abi);
                        self.last_revert = Some(decoded.clone());
                        decoded
                    }
                    _ => String::new(),
                }
            },
        };
        let dispatcher = is_dispatcher(&self.functions, location.as_ref());
        self.last_gas_used = raw.gas_used;
        (view, hits, dispatcher)
    }

    /// Accumulate per-opcode and per-line gas, as Python's `_record_gas`.
    fn record_gas(&mut self, raw: &CoreSnapshot) {
        let Some(previous) = &self.last_raw else { return };
        if previous.depth != raw.depth || previous.address != raw.address {
            return;
        }
        let spent = raw.gas_used.saturating_sub(self.last_gas_used);
        if spent == 0 {
            return;
        }
        let mnemonic = previous.mnemonic.clone();
        *self.gas_by_opcode.entry(mnemonic).or_insert(0) += spent;
        if let Some(frame) = self.frames.last() {
            if let Some(location) = frame.location(previous.pc) {
                if !location.is_generated() {
                    *self.gas_by_line.entry((location.file_id, location.line)).or_insert(0) += spent;
                }
            }
        }
        self.last_gas_used = raw.gas_used;
    }

    /// Take a fresh engine snapshot in the same view shape.
    pub fn snapshot(&mut self) -> Result<SnapshotView, String> {
        let raw = self.engine.snapshot().map_err(|error| error.to_string())?;
        let reason = pause_reason(&raw);
        let (view, _, _) = self.build_view(&raw, reason, String::new());
        Ok(view)
    }

    pub fn state(&mut self, command: StateCommand) -> Result<chasm_revm_core::CommandValue, String> {
        self.engine.state(command).map_err(|error| error.to_string())
    }

    pub fn set_stack(&mut self, index: usize, value: U256) -> Result<U256, String> {
        self.engine.set_stack(index, value).map_err(|error| error.to_string())
    }

    pub fn set_gas(&mut self, value: u64) -> Result<u64, String> {
        self.engine.set_gas(value).map_err(|error| error.to_string())
    }

    pub fn set_pc(&mut self, value: usize) -> Result<usize, String> {
        self.engine.set_pc(value).map_err(|error| error.to_string())
    }

    pub fn write_memory(&mut self, offset: usize, data: Vec<u8>) -> Result<usize, String> {
        self.engine.write_memory(offset, Bytes::from(data)).map_err(|error| error.to_string())
    }

    pub fn read_storage(&mut self, key: U256) -> Result<U256, String> {
        self.engine.read_storage(key).map_err(|error| error.to_string())
    }

    pub fn write_storage(&mut self, key: U256, value: U256) -> Result<U256, String> {
        self.engine.write_storage(key, value).map_err(|error| error.to_string())
    }
}

fn raw_step(raw: &CoreSnapshot) -> RawStep {
    RawStep { pc: raw.pc, depth: raw.depth, address: raw.address, mnemonic: raw.mnemonic.clone(), stack_len: raw.stack.len() }
}

fn pause_reason(raw: &CoreSnapshot) -> &'static str {
    match raw.reason {
        chasm_revm_core::PauseReason::Step => "step",
        chasm_revm_core::PauseReason::Breakpoint => "breakpoint",
        chasm_revm_core::PauseReason::OutOfGas => "out_of_gas",
        chasm_revm_core::PauseReason::Revert => "revert",
    }
}

fn frame_kind(kind: chasm_revm_core::FrameKind) -> &'static str {
    match kind {
        chasm_revm_core::FrameKind::Call => "call",
        chasm_revm_core::FrameKind::CallCode => "callcode",
        chasm_revm_core::FrameKind::DelegateCall => "delegatecall",
        chasm_revm_core::FrameKind::StaticCall => "staticcall",
        chasm_revm_core::FrameKind::Create => "create",
        chasm_revm_core::FrameKind::Create2 => "create2",
    }
}

fn empty_view(raw: &CoreSnapshot, stop_reason: &str) -> SnapshotView {
    SnapshotView {
        step: raw.step,
        pc: raw.pc,
        opcode: raw.opcode,
        mnemonic: raw.mnemonic.clone(),
        depth: raw.depth,
        gas_remaining: raw.gas_remaining,
        gas_used: raw.gas_used,
        gas_limit: raw.gas_limit,
        gas_refund: raw.gas_refund,
        address: raw.address,
        code_address: raw.code_address,
        sender: raw.caller,
        origin: raw.origin,
        value: raw.value,
        calldata: raw.calldata.to_vec(),
        is_static: raw.is_static,
        stack: raw.stack.clone(),
        memory_size: raw.memory_size,
        memory: raw.memory.to_vec(),
        contract_name: None,
        source_key: None,
        file_id: -1,
        line: 0,
        col: 0,
        end_line: 0,
        jump: "-".to_string(),
        function: None,
        backtrace: Vec::new(),
        locals: Vec::new(),
        stop_reason: stop_reason.to_string(),
        hit_breakpoints: Vec::new(),
        internal_len: 0,
        annotation: String::new(),
    }
}
