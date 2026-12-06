# Rust migration parity contract

The debugger moves from Python to Rust without a redesign. This file is the agreement
checked before the native frontend becomes the default, and it names the reference each
piece is compared against. The Python frontend on branch `rust-debugger-parity`
(`4bddc07`) is the oracle until the cutover.

## What "1:1" means here

- **Terminal output:** the fullscreen layout, pane contents, colours and ANSI attributes,
  borders, scroll behaviour, focus, selection and copy, prompt editing history, palette,
  keybindings, and the order of log lines and status text are compared cell by cell
  against the Python frontend. No redesign.
- **Behaviour:** CLI subcommands, flags, aliases, exit codes, `-x` ordering, stop and
  frame transcripts, source/variable/gas output, breakpoint semantics, checkpoint and
  restart, and offline capture replay are compared as transcripts.
- **Contracts:** the three interfaces stay distinct and versioned as they are today:
  `chasm-debugger/1` (headless JSON-RPC), `chasm-web-debugger/1` (worker JSONL), and MCP
  stdio. A change in any of them is a parity break, not an implementation detail.
- **Python drivers:** an unmodified `.py` web3.py driver keeps working through an
  optional Python adapter. The native CLI, TUI, session and Foundry paths do not depend
  on the interpreter.
- **Recorded limits:** source-mapped replay receipts are a regression fixture, not
  consensus or historical-mainnet proof. Live upstream validation is not a parity gate.

## Frozen reference

`tests/parity/reference/` is generated from the Python frontend and committed:

| File | Contents | Generator |
|---|---|---|
| `modules.json` | source maps, instruction pcs, disassembly, line indexes, all 256 opcode names, CBOR metadata stripping, artifact lookup, code-index line snapping, the WorkshopVault `FunctionIndex` and locals index (declaration pcs included), and a scripted breakpoint/watchpoint session | `tests/parity/gen_mapping_reference.py` |
| `policy.json` | 616 stop-policy decisions plus four multi-step runs (`step 3`, `next` through a call, `finish`, `until`) | `tests/parity/gen_policy_reference.py` |
| `session.json` | frame transitions on real JUMP `i`/`o` markers, the interleaved backtrace, and breakpoint hits with conditions/ignore/temporary removal | `tests/parity/gen_session_reference.py` |
| `values.json` | 97 local-value decode/read/read-frame cases on WorkshopVault with synthetic stacks and memory | `tests/parity/gen_values_reference.py` |
| `commands.json` | command parsing corpus, `@file` expansion, difflib `did_you_mean`, convenience variables, escapes, word formatting, and the help strings | `tests/parity/gen_commands_reference.py` |
| `tui.json` | 56 Textual-resolved region sets, 75 pane text/span cases, and 42 layout helpers | `tests/parity/gen_tui_reference.py` |
| `evaluate.json` | type normalisation, source injection, value formatting, local bindings, `msg` rewrites | `tests/parity/gen_evaluate_reference.py` |
| `live.json` | five WorkshopVault runs on a fresh chain (`step`, `next` over `_fee`, `step`+`finish`, `stepi`, and an `Error(string)` revert): every pause's pc, gas, stack, memory, source line, stop reason, annotation, backtrace and locals, plus the final success and gas | `tests/parity/gen_live_reference.py` |
| `bank-build-info.json` | Bank, Callee, Locals and Vault from `tests/contracts`, compiled once with solc 0.8.28 so the Rust tests need no compiler | `tests/parity/gen_fixture_build.py` |
| `flow.json` | 14 Bank/Callee runs on a fresh chain: constructor `next`/`stepi`, `step` into and `next` over an external CALL, `finish` out of Callee, `stepi`/`nexti` across CALL, write/access/read storage watchpoints (one scoped to another address), a memory watchpoint, function/line/opcode/pc breakpoints with an ignore count and temporaries, line snapping, and `Error(string)`/`require`/`Panic` reverts; every pause, the created addresses, the breakpoint listing and hit counts | `tests/parity/gen_flow_reference.py` |
| `inspect.json` | the session inspect API on a stop inside Callee (nested CALL) and inside `Bank._credit`: frame selection, disassembly, locals, memory/code/balance/nonce/logs/warmth reads, `find_needle`, storage/transient reads, storage/balance/local/stack/memory/gas/pc writes, `reseat`/`bind_local`, refusals and their texts, and the snapshot after the writes | `tests/parity/gen_inspect_reference.py` |
| `console.json` | 383 console.log payloads: every selector in the 352-entry table plus malformed ones | `tests/parity/gen_console_reference.py` |
| `evaluator.json` | 31 expressions evaluated through the real solc at a Bank `_credit` stop: state variables, arithmetic, literals, `msg` bindings, a frame local, a void statement, a revert, struct/unknown-name decode failures, negative and wide integers, plus `ptype`, the kept-statement commit, `want_bool` conditions and the compile count at every step | `tests/parity/gen_evaluator_reference.py` |
| `protocol.json` | every `web/protocol.py` validator over valid and invalid inputs (81 cases, including character-vs-byte text bounds and 2**256-1 words), bounded `json_value` conversion (truncation, big integers, depth), and the JSONL loop of `web_service.serve`: duplicate keys, NaN/Infinity, an empty line, oversize-line draining and shutdown | `tests/parity/gen_protocol_reference.py` |
| `inventory.json` | CLI subcommands and top-level options, 72 command verbs in 7 groups, 19 keybindings, 14 help topics, TUI geometry | `tests/parity/gen_inventory.py` |
| `help/*.txt` | the `--help` screen of every subcommand | `tests/parity/gen_inventory.py` |
| `cheats.json` | 367 cheatcode calls covering all 229 registered selectors, their specs, `_fmt`/listing/`cheat_name`, argument parse/encode/format (48 typed arguments as `_cheat_arg` builds them: evaluated arrays, `bytes`/`bytesN`, void calls, out-of-range ints, notes), and the full mutable cheat state after every call | `tests/parity/gen_cheats_reference.py` |
| `commands_live.json` | 311 debugger commands across 6 Bank/Callee scenarios (every verb and alias in the seven groups, 68 recorded error paths, breakpoints/watchpoints, moves, writes, disassembly windows, `x` continuation, displays, help topics) with each result and the snapshot after it | `tests/parity/gen_command_transcripts.py` |
| `provenance.json` | the `provenance`/`why` verbs over a Bank/Callee forward run (enable, next/continue/finish/step, out-of-range and negative indices, the `KeyError: 'via'` early-return quirk, stale records after `off`, restart dropping records while keeping the flag) plus direct event→record→`why_stack` sequences at several depths, the recorder's enabled/truncate/clear states and `structlog` windows | `tests/parity/gen_provenance_reference.py` |
| `tui_app.json` | 22 cases, 497 steps, 2,658,248 styled cells: fullscreen at 150x46 and 230x46, resize, startup commands, palette/toasts, CJK/emoji/combining marks, prompt editing/selection/paste/scroll, Maximize/Minimize, Keys panel and its scrollbar, palette list scrolling, drag auto-scroll, ANSI theme switching, every true-colour theme (nord and textual-light through every chrome role, the other 17 through the panes and the palette backdrop), screenshot success/failure/Unicode, and pane scrollbar paging/thumb dragging. Every cell and cursor plus focus, history, scroll/anchors, selections, notifications and lifecycle state. SVG images are compared structurally after expanding runs into glyphs and cell backgrounds (`compare_svg.py`), not by generated segment IDs | `tests/parity/gen_tui_app_reference.py` |
| `assembly.json` | the inline-assembly surface: `has_builtin_head`/`lexes` over valid, invalid and ambiguous lines, the builtin listing, and `run` transcripts for arithmetic, memory, storage, calldata, keccak and the failure paths, each with the rows it returned and the VM state after it | `tests/parity/gen_assembly_reference.py` |
| `bip39.json` | `deriveKey` in all nine eth-account wordlists (two indices plus padded spacing each), NFC-typed Spanish/French/Korean phrases that NFKD must decompose, a phrase of characters both Chinese lists share (resolved to simplified), and the refusals: unknown word, ambiguous language, bad checksum, empty phrase, unexpanded prefixes | `tests/parity/gen_bip39_reference.py` |
| `doctor.json` | `doctor` in four environments (as found, a working `CHASM_SOLC` override, a broken one, and `CHASM_NO_CACHE` listed among the overrides): exit code and stdout bytes, CRLF included; only the interpreter line is normalised | `tests/parity/gen_doctor_reference.py` |
| `compile.json` | `compile --no-cache --no-install` over 8 targets (directories, single files, a Foundry project and test, a standalone tree, `--solc`, a missing path): exit code, stdout, stderr bytes | `tests/parity/gen_compile_reference.py` |
| `run.json` | 9 `run --console` sessions on `tests/foundry_project`: two tests in one run, step/finish/info/x/list, `-x` before the banner, `-m`/`--match-contract`, no match, blank-line repeat with EOF, a stray option after the script, a missing script | `tests/parity/gen_run_reference.py` |
| `worker.json` | 10 `chasm-web-debugger/1` sessions, 132 requests: envelope and parameter validation before a session, stepping, `run_to`, breakpoints/watchpoints, evaluate, every mutation target, the command allowlist, launch breakpoints with `pause_at_entry: false`, a run to the end, EOF, offline captures (raw bytecode and source-mapped with build-info: report, `export_capture`, `fork_info`, restart) and their refusals; every stdout byte | `tests/parity/gen_worker_reference.py` |
| `mcp.json` | 5 MCP stdio sessions, 163 messages: the handshake and init gate, `tools/list` (44 schemas), protocol edges (non-JSON, batches, bad ids, unknown methods), pydantic argument coercion and its error text, a Foundry session through every tool, and offline replay/fork sessions with their refusals; every response line |
| `mainnet.json` | 21 `chasm replay`/`chasm fork` invocations: offline captures, `--capture` round trips (the file's bytes), receipt mismatches, strict Cancun validation, and online cases against `fork_fixture.py` (a synthetic RPC on 127.0.0.1 port 0, URL passed only through `CHASM_TEST_RPC`); stdout, stderr, exit code | `tests/parity/gen_mainnet_reference.py` |
| `cache.json` | 13 `compile --no-install` steps on a scratch copy of `tests/foundry_project`: cold build, hit, a one-source partial rebuild, `--force`, `--no-cache`, a removed `out/`, `CHASM_NO_CACHE`, a corrupt unit, a library edit (partial through importers), two library edits (past the partial limit), a new source that shifts every id (and needs a `Token.1.json` artifact), an edit after it; output, every artifact byte, every unit's JSON and `index.json` with ranked timestamps after each step | `tests/parity/gen_cache_reference.py` |
| `abi.json` | 156 `eth_abi.decode` outcomes: nested tuples, sized and dynamic arrays, wide ints, bytes and strings, plus seeded corruptions, bad pointers, invalid UTF-8 and a three-word static head; `repr()` and `str()` of each value | `tests/parity/gen_abi_reference.py` | `tests/parity/gen_mcp_reference.py` |
| `cli.json` | 17 parser-level invocations through `python -m chasm_debugger`: exit code, stdout and stderr for the help screens, an unknown command, missing required arguments (including argparse's REMAINDER rule), an unknown flag and a missing option value | `tests/parity/gen_cli_reference.py` |

Regenerate with the debugger virtualenv:

```bash
.venv/Scripts/python.exe tests/parity/gen_mapping_reference.py
.venv/Scripts/python.exe tests/parity/gen_policy_reference.py
.venv/Scripts/python.exe tests/parity/gen_session_reference.py
.venv/Scripts/python.exe tests/parity/gen_values_reference.py
.venv/Scripts/python.exe tests/parity/gen_commands_reference.py
.venv/Scripts/python.exe tests/parity/gen_tui_reference.py
.venv/Scripts/python.exe tests/parity/gen_evaluate_reference.py
.venv/Scripts/python.exe tests/parity/gen_live_reference.py
.venv/Scripts/python.exe tests/parity/gen_evaluate_reference.py
.venv/Scripts/python.exe tests/parity/gen_evaluator_reference.py
.venv/Scripts/python.exe tests/parity/gen_protocol_reference.py
.venv/Scripts/python.exe tests/parity/gen_cli_reference.py
.venv/Scripts/python.exe tests/parity/gen_assembly_reference.py
.venv/Scripts/python.exe tests/parity/gen_bip39_reference.py
.venv/Scripts/python.exe tests/parity/gen_cheats_reference.py
.venv/Scripts/python.exe tests/parity/gen_command_transcripts.py
.venv/Scripts/python.exe tests/parity/gen_provenance_reference.py
.venv/Scripts/python.exe tests/parity/gen_tui_app_reference.py
.venv/Scripts/python.exe tests/parity/gen_doctor_reference.py
.venv/Scripts/python.exe tests/parity/gen_compile_reference.py
.venv/Scripts/python.exe tests/parity/gen_run_reference.py
.venv/Scripts/python.exe tests/parity/gen_worker_reference.py
.venv/Scripts/python.exe tests/parity/gen_mcp_reference.py
.venv/Scripts/python.exe tests/parity/gen_mainnet_reference.py
.venv/Scripts/python.exe tests/parity/gen_abi_reference.py
.venv/Scripts/python.exe tests/parity/gen_cache_reference.py
.venv/Scripts/python.exe tests/parity/gen_inventory.py
```

Regenerating is a deliberate act: a diff there means the Python behaviour changed, and
the Rust port has to follow or the change needs to be justified.

## Module map

| Python | Rust | Status |
|---|---|---|
| `srcmap.py` | `rust/debugger/src/mapping.rs` | ported, differential test |
| `disasm.py` | `rust/debugger/src/disasm.rs` | ported, differential test |
| `compile/metadata.py`, `compile/model.py` | `rust/debugger/src/metadata.rs`, `artifact.rs` | ported, differential test |
| `session/code.py` | `rust/debugger/src/code.rs` | ported (pending-breakpoint resolver added with the session) |
| `frames.py` (AST index) | `rust/debugger/src/frames.rs` | ported, differential test |
| `breakpoints.py` | `rust/debugger/src/breakpoints.rs` | ported, differential test |
| `locals/` (index, layout, values) | `rust/debugger/src/locals/` | ported, differential tests |
| `session/revm.py` stop policy | `rust/debugger/src/session/policy.rs` | ported (616 decisions), differential test |
| `session/revm.py` frame state | `rust/debugger/src/session/frames.rs` | `_advance_internal`, `_reconcile_internal`, `_sync_frames`, `_breakpoint_hits`, differential test |
| `session/revm.py` live loop | `rust/debugger/src/session/evm.rs` | `LiveSession` drives the engine: full `_sync_breakpoints`, write/read watchpoints, console host calls, opcode provenance recording, `break_at_*`/`watch_*`, deployments; `live.json`, `flow.json` and `provenance.json` match |
| `session/provenance.py` | `rust/debugger/src/session/provenance.rs` | recorder, backward slice (`why_stack`), early-return and `via` quirks, `structlog`; `provenance.json` gate |
| `compile/importer.py` | `rust/debugger/src/importer.rs` | build-info import, exercised by the flow gate |
| `cheatcodes/console.py` | `rust/debugger/src/console_log.rs` | console.log table and strict decoding |
| `cheatcodes/` (registry, cheats, assertions, convert, env, wallet, args) | `rust/debugger/src/cheatcodes/` | ported; 229/229 selectors called by `cheats.json`, full state compared after every call |
| `evaluate/evaluator.py`, `compile/solc.py` | `rust/debugger/src/evaluate/evaluator.rs`, `compile/solc.rs` | compile, probe, cache, decode; gated end to end |
| `evaluate/` host glue | `rust/debugger/src/evaluate/host.rs` | engine host, local bindings, the breakpoint-condition hook |
| `web/protocol.py`, `web_service.py`, `web/service.py` | `rust/debugger/src/web/`, `src/bin/chasm-native-worker.rs` | validators, the JSONL loop and the service; Foundry mode native, `worker.json` gate |
| `mcp_server/driver.py`, `serialize.py` | `rust/debugger/src/driver.rs` | the shared driver behind the worker and MCP; Foundry targets |
| `mcp_server/tools.py` + MCP SDK/pydantic surface | `rust/debugger/src/mcp/`, `src/bin/chasm-native-mcp.rs` | handshake, gate, tool table, pydantic coercion and error text; `mcp.json` gate |
| `doctor.py`, `compile/` (Foundry config, sources, imports, solc resolution) | `rust/debugger/src/doctor.rs`, `foundry.rs`, `rich.rs` | `doctor.json`, `compile.json` gates (never installs, never downloads) |
| `foundry.py` (`RevmTestsDriver`, discovery, selection) | `rust/debugger/src/runner/tests_driver.rs`, `foundry.rs` | `run.json` gate |
| `session/snapshots.py` | `rust/debugger/src/session/snapshots.rs` | `build_backtrace`, differential test |
| `session/framelocals.py` | `rust/debugger/src/session/framelocals.rs` | ported, differential test |
| `evaluate/injection.py`, `evaluate/bindings.py` | `rust/debugger/src/evaluate/` | ported (compile/run glue pending), differential test |
| `commands/{parsing,result,render,help}.py` | `rust/debugger/src/commands/` | ported, differential test |
| `tui/{layout,panes,theme,pane,opcodes}.py` | `rust/debugger/src/ui/` | layout, pane text/spans and theme ported, differential test |
| `tui/app.py`, `tui/pane.py` event loop | `rust/debugger/src/ui/app/`, `src/ui/terminal.rs` | app state, keys, prompt/history, palette, rendering and the Crossterm driver; `tui_app.json` cell-by-cell gate |
| `assembly/` (parser, builtins, execute) | `rust/debugger/src/assembly/` | Yul parser, builtin table and execution against the live frame; `assembly.json` gate |
| `commands` verb handlers, `console.py` | `rust/debugger/src/commands/{processor,execution,breaking,inspecting,info,symbols,mutation,misc}.rs`, `src/console.rs` | ported; 311-command transcript gate covers 72/72 verbs and aliases |
| `fork/` (validation, metadata RPC, headers, plans, execution), `capture.py` | `rust/debugger/src/fork/`, `session/evm/fork.rs` | replay, fork and offline capture for the CLI, worker and MCP; `mainnet.json`, `worker.json`, `mcp.json` gates |
| `cache.py`, `compile/build.py` (cache and partial builds), `artifacts.py` | `rust/debugger/src/build_cache.rs`, `foundry.rs` | units, index, partial merge and `out/chasm` artifacts, interchangeable with Python's files; `cache.json` gate |
| `decode.py` (calldata via `eth_abi.decode`) | `rust/debugger/src/abi_decode.rs`, `decode.rs` | strict decoder; `abi.json` gate |
| `cli.py` | `rust/debugger/src/cli.rs`, `runner.rs`, `src/bin/chasm-native.rs` | parser gated; `doctor`, `compile` and `run <test>.sol --console` run natively and are gated; `run <script>.py` hands the command line to `python -m chasm_debugger` |

The Rust crate uses the existing REVM engine in `rust/core`; it never calls the PyO3
extension. New crates are members of the root `Cargo.toml` workspace.

## TUI geometry (from `chasm.tcss`)

Recorded in `inventory.json` as `tui_layout`, restated here for the renderer tests:

- one-line status bar; main area split 67% left / 33% right;
- left: source (`1fr`, min 6) above a 45% low-level row (min 8) split 25% disassembly /
  31% stack / 44% memory;
- right: 30% call stack (min 5) / 34% variables (min 5) / storage `1fr` (min 5);
- command log 30% (min 4) with a three-row prompt;
- no footer and no F3 pane-focus mode.

## Keys and lifecycle (from `tui/app.py`)

F1 help, F2 low-level toggle, F5 continue, F6 finish, F7 step, F8 next, F9 source
breakpoint toggle, F10/F11 opcode step/next, Esc focuses the prompt, Up/Down recall
history, blank Enter repeats, Ctrl/Cmd+L clears the log, Ctrl/Cmd+Q exits. Ctrl+C copies
a live selection and otherwise quits; Cmd+C copies without quitting. Chasm binds Cmd+P
for the palette, so Textual does not add its own Ctrl+P. Mouse reporting is on unless
`--no-mouse`.

## Behaviour quirks that are part of parity

Record these as decisions, not accidents:

- Console mode runs `-x` commands **before** the banner; fullscreen runs them **after**
  the first stop, one at a time, and refreshes panes when the sequence drains. The
  Textual-import fallback currently enters console mode **without** `-x`.
- `LineIndex` counts characters (`len(line)`), not bytes, so a non-ASCII source line
  shifts offsets. The Rust port mirrors this until the behaviour is changed on purpose.
- The web worker's Foundry launch is the safe path: existing project, pinned installed
  native solc, no dependency install and no project cache/artifact writes. The MCP
  driver path is broader; do not merge the two.
- A finished worker (`status.ok`) is not EVM success (`status.execution.success`), and a
  replay baseline mismatch is a separate value.
- `chasm_get_status(stack_top=...)` is accepted by the MCP schema but not forwarded; the
  native server keeps that behaviour until the schema is revised deliberately.

## Validation record

The gates above are checked two ways:

- **Determinism.** Every generator is run twice; the references must be byte-identical
  between runs and with the committed copy.
- **Mutation.** `rust/debugger` is mutated at 13 load-bearing points (PUSH width,
  character vs byte offsets, CBOR key validation, function range end, contract-scoped
  breakpoints, shadowing tie-break, `nexti` depth, counted-step re-anchoring, the slot
  stack height, collapsed generated frames, hit counting with ignore counts, unbindable
  locals, the ether display boundary). Each mutant must fail at least one parity test.

Bugs found and fixed by this pass, each now pinned by a reference case:

- The log markup parser dropped extra backslashes before `[`; Textual keeps all but the
  last: two backslashes then `[b]` render one backslash then `[b]`.
- The live session passed the snapshot's `error` reason to the stop policy, so a revert
  never surfaced; Python decides on the engine's raw `revert`.
- A pause after `finish` reported `step`; Python reports `finish`.
- Revert stops now carry the decoded reason as their annotation (`decode_revert`).
- `console.log(address)` printed a checksummed address; the pinned eth_abi prints it in
  lowercase, so the Rust decoder does too.
- Dropping an engine paused inside a nested CALL hung: the abort halted only the inner
  frame, and the caller paused again on its next breakpoint with nobody to resume it.
  The inspector now halts every frame once an abort is requested
  (`rust/core/tests/prototype.rs`, `dropping_a_session_paused_in_a_nested_call_does_not_hang`).
  That alone did not settle the flaky `chasm-revm-core --test fork` (`0xc0000409`); the
  real cause was in the test's RPC mock. On Windows an accepted socket inherits the
  listener's non-blocking mode, so a header read racing the client's write failed with
  `WouldBlock` (10035); the mock thread panicked, the test then failed, and `Mock::drop`
  panicked again in `join().unwrap()` while unwinding, which aborts the process. The mock
  now sets the stream blocking and only re-raises its own panic when the test is not
  already unwinding (`slow_single_frame_remote_reads_timeout...` went from 9/12 failing
  runs in isolation to 0/12).
- `vm.prank(alice)` followed by a call that carries value panicked the engine inside
  revm's journal (`inner.rs:480`, `Option::unwrap()` on `None`): the prank rewrote
  `inputs.caller` to an account the transaction had never touched, and the value transfer
  assumes the caller is already journaled. `apply_prank` now loads the pranked sender
  first. Every `examples/bank` test does exactly this, so the Python frontend (same core)
  crashed on it too; `rust/core/tests/prototype.rs`
  `a_pranked_call_with_value_transfers_from_an_untouched_sender` pins it.

The ABI codec (`rust/debugger/src/abi.rs`) is a hand-written strict encoder/decoder, because
the Python side's `eth_abi` is the oracle and its refusals are user-visible text: a struct
result reports `Parse error at '.Acco' (column 5) in type string 'Bank.Account'`, and an
unknown name reports `No matching entries for 'Foo' in decoder registry`. `abi.rs`
reproduces those, so `accounts[msg.sender]` fails in both frontends with the same message.

Mutation passes, one per gate, each mutant rebuilt and required to fail:

- protocol: character-vs-byte text bounds, the 2**53 integer boundary, the oversize-line
  drain (the first survived until an `é`-at-the-boundary case was added);
- evaluator: the compile cache key, the `_clean_solc_error` prefixes, address casing;
- cheatcodes: an assertion message, a selector, `prank` persistence, the base-0 leading
  zero rule, nested repr, the one-tuple comma;
- BIP-39: Hangul final-consonant decomposition, the Chinese subset rule, NFKD before
  expansion (the first two survived until NFC Korean and a shared-character Chinese
  phrase were added);
- commands: the `c` alias, an `x` format prefix, an `info breakpoints` column, the
  `undefined command:` text;
- CLI: a help column, the usage grouping, the REMAINDER rule (the help width itself was
  found this way: argparse measures `COLUMNS - 2`);
- TUI app: a key binding, the pane split, history recall. The evaluator gate pins raw output bytes,
gas and the compile count, so a cache-key or formatting slip fails it.

TUI palette and toasts: the pre-layout anchor and its 12-column render, the fuzzy
substring boost, the empty-query sort, the no-matches delay, the palette's opening
cursor, toast expiry at the deadline, toast width, the clipboard warning's timeout and
the warning accent; each mutant fails the gate. The ConPTY smoke test fails when the
mouse release is chained with the screen restore again.

Build cache: the schema in the settings hash, the hash's separators, the partial limit,
the partial notice, CRLF artifacts, the duplicate-name suffix (survived until a second
`Token` was added), the unit limit, `CHASM_NO_CACHE`, the artifact `id`. Two survive: the
gzip level (Python reads either; the gate compares decoded units) and the merge's id
check, which only fires when the source set changes under an identical settings and key
set, which `base_for` already rules out.

Cheat arguments: right-aligned `bytes32` padding, the `bytesN` length bound, the int256
range (survived until `assertEq(2**255, 0)` was added: it must fall through to the
`uint256` overload), bool-as-int, the `bytes` family, `bytes(list)`, the address
pass-through for evaluated bytes, CPython's whitespace strip in `int(bytes)`. Two
survive: a 20-byte bound on binary addresses (no evaluated value reaches `address` as
bytes of another length before `bytes32` takes it) and the exact-type rank 0 vs 1 (no
overload set separates them).

ABI decoder: bytes padding, both pointer bounds, the signed-padding byte, the one-tuple
comma, address padding, the bool word, array pointer validation and the static head of a
sized array (the last two survived until hand-built cases were added), UTF-8 strictness.
One survives: the pointer's upper bound, because any pointer past the payload also fails
the later read.

Runner, worker and MCP passes:

- run: deploying with the test breakpoints installed (Python's `deploy` does not sync
  them, so setUp would stop early), `$sp`/small-int values in `x` and `watch` (they come
  back as `EvalValue::Int`), the `debugging N test(s)` line. The advance-to-first-test
  loop survives: with deploy no longer pausing, the first stop is already the test body
  in this corpus.
- worker: `stack_delta` order, an unknown snapshot field, per-opcode gas measured against
  the previous raw pause, universal newlines for sources, the JSON `\f` escape (survived
  until a pinned control-character string was added, which also found `\x7f` must be
  escaped), `pause_at_entry: false`.
- MCP: the repr truncation width, pre-parsing for `str` fields, `find_bytes` and
  `why_stack` key order (all three survived until the corpus called them), `bytes.count`
  overlap (pinned by a unit test), the bool vocabulary, the latest handshake version,
  the init gate, CRLF line endings.

Found by these gates and fixed: sources are read with universal newlines (a CRLF test
file otherwise shifted every offset and changed the bytecode metadata), breakpoint
conditions were never evaluated in native runs (no condition hook was installed), and a
resnapshot after a gas write must count the change again as Python's `_record_gas` does.

Mutation pass on the flow gate (watch annotation, SLOAD read watch, deployment record) kills
each mutant. Two survive and are recorded rather than hidden: dropping the contract filter
when installing engine breakpoints only adds engine pauses that `_breakpoint_hits` filters
anyway (no visible difference, a performance detail), and the MSTORE8 write width is not
exercised because Bank has no MSTORE8.

Live drag: seven rebuilt mutants are rejected (no highlight on movement, copying
before release, clearing the old selection on mouse down, reversed single-pane
endpoints, an inclusive cross-widget end, dropping intermediate panes and dropping
log text). The 28-step drag case was recorded twice with identical results.

Pane scrollbars: six rebuilt mutants are rejected (paging by one row, losing the
virtual/window ratio, accumulating deltas instead of using the grab origin, the
active colour, failing to copy on release and clearing the retained selection).

True-colour themes: 26 rebuilt mutants. 24 are rejected: the palette mapping, the
66% dim blend, the 60% backdrop blend and its text fill, the selection alpha and the
dim-after-selection order, content-only text colour, the log rule, prompt edges,
status text, the Keys panel while maximized, toasts between backdrop and palette,
the hatch glyph, the placeholder colour and wrap, error toast titles, toast text,
Keys dim/header colours, palette help/placeholder colours, toast and block-cursor
roles and the maximized prompt width. Two survive as equivalent mutants: the
palette's top rule and frame share one colour in all 19 themes, as do the selected
and unselected option foregrounds. Recording them found a gate bug: a case that took
a screenshot without a `screenshot_` name wrote into the real Downloads folder; the
gate now redirects every case that takes a screenshot. Also found and fixed: the
Keys panel stays docked while maximized and narrows the maximized prompt, and Rich
word-wraps the placeholder at one cell past the content width.

Drag auto-scroll: 13 rebuilt mutants; 9 are rejected (the band size and speed, the
vertical-delta start condition, edge-proportional speed in both directions, the scroll
direction, the immediate first step, the below-last-line end and the move hook).
Four survive as equivalent: the two room-to-scroll guards (the scroll clamps anyway
and only a stopped timer would differ), the half-height cap on the band (every
scrollable pane here is at least six rows tall) and clearing the timer on release
(the release also drops the drag anchor, which ends every tick). The 47-step case
was recorded twice with identical results. Replaying it showed Pilot inserts a
`MouseMove` before every `MouseUp`, which the gate now repeats; a real terminal does
not send it.

Keys/palette scrollbars: 15 rebuilt mutants; 14 are rejected (both hit columns, the
Keys scroll rounding and window size, the palette's query reset, highlight
scrolling and least-distance scroll, the modal mouse capture, the active screen's
selection, TextSelected after a press on another screen, both thumb colours). One
survives as equivalent: syncing the palette thumb only when the scroll changed
(Textual's `watch_scroll_y`) cannot differ while the list's height is fixed between
queries. Two guards whose mutants survived were removed as redundant.

## Known gaps (not yet 1:1)

Recorded rather than hidden. Each is either outside the recorded corpus or a deliberate
bound on this pass:

- **`json_value` bytes:** the driver builds `0x…` strings itself (memory, calldata, logs),
  which the worker gate compares byte for byte; `json_value` never sees raw bytes.
- **TUI, themes:** all 21 picker themes are native and gated. The 19 true-colour
  themes read their chrome from `ui/theme_table.rs`, which
  `tests/parity/gen_theme_table.py` samples from cells Textual actually rendered (so
  `auto` contrast, alpha and tints are already resolved). Content colours go through
  the theme's terminal palette (Monokai/Alabaster, as Textual's `ANSIToTruecolor`),
  `dim` becomes a 66% blend against the final cell background, the screen selection
  is an alpha blend, the palette backdrop is a 60% `$background` blend and the
  maximized view draws its `hatch`. Only the colours the corpus reaches are sampled;
  a role no Chasm widget draws (e.g. `$footer-*`) is not in the table.
- **TUI, screenshots:** Screenshot writes an SVG locally with Rich's export geometry,
  CSS and window chrome; success/failure toasts are gated. The image gate compares
  glyph positions/styles, cell backgrounds, clips, fonts and chrome, without fetching
  fonts or rasterizing. XML is not byte-identical: native runs are joined by cell
  style, and its generated ID does not hash Textual's private `Segment.meta` repr.
  Native delivery is synchronous rather than Textual's 0.1 s timer plus save thread.
- **TUI, first paint:** Textual anchors the panes in `on_mount`, before the first
  layout, so each pane renders at the clamped 12-column width and scrolls the anchor
  row to the top, which reads as a user scroll. The port reproduces that first frame
  (`App::prelayout`); the next stop re-anchors as usual.
- **TUI, worker model:** commands run on a worker thread (`App::spawn_effects`), as
  Textual's `@work(thread=True)` `_execute` does. The loop keeps painting
  `running ...`, reads keys and mouse, and ticks toasts and auto-scroll while
  `continue` runs; a second command is refused with a bell; `poll_worker` delivers the
  result like `CommandDone`. A panic in a command, or a worker that vanishes, becomes
  an error line and clears `busy`, so the prompt is never wedged. Pane refreshes wait
  for the running command, as Textual queues `_gather` behind it. This needed the
  whole session to be `Send`: `Rc` caches became `Arc`, the condition hook's
  `Rc<RefCell<Evaluator>>` an `Arc<Mutex<..>>`, and every boxed trait object
  (`CheatHandler`, `TransactionDriver`, `ExpressionEvaluator`, `CheatExecutor`,
  `AssemblyRunner`, `RestartFactory`, `Clipboard`, `CommandExecutor`) is `Send`.
  The gate cannot record a wall-clock repaint, so `tests/worker_thread.rs` pins the
  behaviour with a gated executor (5 mutants, all rejected, after a first run
  showed a survivor in the vanished-worker path). F9 checks `busy` before reading
  breakpoints, so it does not block on the worker's session lock; cursor blinking
  has its own deadline rather than restarting on every worker poll. A caught worker
  panic does not invoke the terminal-restoring panic hook. On exit the terminal is
  restored before detaching, but detachment can still wait for an in-flight command:
  prompt cancellation and bounded shutdown are not yet gated.
- **TUI, input and mouse:** prompt selection, horizontal scrolling, word motion,
  cut, local clipboard paste and bracketed paste are gated. Live drag highlight and
  copying on release are gated across source, low-level panes, columns and the log,
  in both directions. Pane vertical scrollbar paging and captured thumb dragging
  are native; a 21-step source-pane case covers clamping, fractional positions,
  dark/light active colours and re-copying the retained selection on release.
  The Keys panel's and the palette list's scrollbars take the same track paging,
  thumb dragging and hover/active colours (a 51-step case, including the palette's
  modal capture of the mouse, the highlight scrolling the list and a query resetting
  it). Dragging a selection into the top or bottom three rows of a scrollable pane
  auto-scrolls it, faster towards the edge, on Textual's 60 FPS cadence (the gate
  drives the ticks by hand, since a wall-clock timer would not be deterministic). A
  drag past the last line selects to its end. Horizontal scrollbar rendering remains
  a gap. Palette input still has its
  older scalar editing path rather than all prompt selection/paste semantics.
- **TUI, character width:** widths follow Rich 14's per-grapheme measure, with the
  table generated from Rich itself (`gen_cell_table.py`, Unicode 17): ZWJ sequences,
  flags, keycaps, VS16/VS15, skin tones, stacked marks, Hangul jamo, tag sequences,
  and a mark that lands in its own style run all match, in the log, prompt, toasts,
  wrapping, cursor position and screenshots (a 17-step case). Textual styles single
  characters, so a cursor or selection inside a joined sequence splits its strip
  segments and their widths stop adding up; the gate does not place the cursor
  inside one. The mutation pass rejects 9 of 10 mutants; the survivor (a
  zero-width character updating the VS16 target) only differs for a VS16 that follows
  a zero-width mark.
- **TUI, cursor:** Textual's `app.cursor_position` is stale until the input value
  changes, so the gate compares `prompt.cursor_screen_offset`; both values are recorded.
- **TUI, real terminal:** `tests/parity/smoke_conpty.py` runs `chasm-native run` for a
  Foundry test inside a private Windows ConPTY, with and without mouse capture: the
  first stop renders, the console resizes, `quit` exits 0, the alternate screen is left
  and the console input mode is restored. It found a real bug: with `--no-mouse`,
  Crossterm's Windows `DisableMouseCapture` fails, and chaining it with
  `LeaveAlternateScreen` skipped the screen restore. No Unix PTY run was made here.
- **CLI execution:** `doctor`, `compile` and `run <test>.sol --console` are native and
  gated. `run <test>.sol` without `--console` opens the native TUI through
  `ui/live.rs::LiveExecutor`; `tests/live_tui.rs` drives it on a live Bank session (F8,
  a typed command, F5), the screen gate stays `parity_tui_app.rs`, and the ConPTY smoke
  test covers the real console. Still on Python: `run <script>.py` (a web3.py
  driver needs the interpreter by design; the native binary delegates to
  `python -m chasm_debugger`, or `CHASM_PYTHON`). `replay`, `fork` and `mcp` are native;
  the worker is `python -m chasm_debugger.web_service` in Python and
  `chasm-native-worker` here, and neither CLI has a `web` subcommand.
- **MCP concurrency:** the SDK answers requests concurrently and the native server in
  arrival order; a client that waits for each response (the gate, and every MCP client
  in practice) sees identical bytes. A `.py` target in `chasm_start_session` is refused
  natively (Python's driver runs the script).
- **Commands, `info frame` estimates:** the estimates counter is fork-only and 0 in every
  driven run, so the estimates line is neither exercised nor printed.
- **Commands, console errors:** the engine's finished record has no error/traceback, so a
  script target that raised in Python prints "the program finished with a failed
  transaction" instead, and the command layer records `ok=true, error=null` for a run
  driven to the end (including a reverted transaction).
- **Commands, seams:** `commands/processor.rs` reaches the evaluator, cheatcodes,
  assembly, restart and clipboard through traits. The differential corpus feeds recorded
  stubs; `commands/live_seams.rs::install` wires the real adapters (the solc evaluator,
  the cheat table, `YulRunner`, the system clipboard, a restart), and
  `tests/live_frontend.rs` proves they work together on a paused Bank session: `p` prints
  a state variable and a local, `vm.warp` lands in the engine, `asm mstore` writes memory,
  and `reset` replays. `RestartFactory` receives `Option<Vec<String>>` because Python
  keeps the retained argv across calls.
- **Restart semantics:** with no script target to re-run, `reset` lets the current
  transaction commit, resets the session state and replays the last transaction on the
  state the session already has. Python re-runs the driver script on a fresh chain, so a
  script's setup state is not rewound here.
- **Commands, finished state:** `run_finished` is `session.finished.is_some() &&
  !session.is_paused()`, because the session keeps the engine's last `Finished` while a
  later transaction is paused.
- **Commands, copies:** `commands/values::plain` does not expand Rich `:emoji:` codes; no
  command output contains one.
- **Commands, decode coverage:** `abi.json` covers strict nested calldata decoding,
  and storage `intN` is tested beyond 128 bits. The remaining storage-layout surface
  outside the synthetic Bank fixtures has not been exhaustively compared.

## Verification gates

1. `cargo test -p chasm-revm-debugger` runs the differential mapping/disassembly gate.
2. Later stages add: stop-transcript goldens on `examples/web-debugger` (source-mapped,
   compiler-free), synthetic replay receipts from `examples/mainnet/synthetic-replay.json`
   (including a missing-witness case), and CLI `--help` diffs against `help/*.txt`.
3. TUI gate: styled cell buffers at 150x46 and 230x46, minimum size, and mid-session
   resize, against the recorded Python screens, plus a real-terminal smoke test on
   Windows ConPTY and Unix PTY.
4. Protocol gate: subprocess transcripts for worker, MCP and headless, including
   malformed/oversize recovery, stdout isolation and shutdown.

The cutover happens only when these gates are green and any remaining difference is
recorded here with a decision.
