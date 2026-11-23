"""Record the Python reference outputs the Rust command layer is checked against.

Run with the debugger virtualenv, from the repository root:
    .venv/Scripts/python.exe tests/parity/gen_commands_reference.py

Writes tests/parity/reference/commands.json. The Rust test
`rust/debugger/tests/parity_commands.rs` reads that file, so the comparison is
deterministic and needs no Python at test time.

`export` style helpers live in the Python reference; nothing here is imported by
the debugger itself.
"""

from __future__ import annotations

import difflib
import json
import random
import tempfile
from pathlib import Path

from chasm_debugger.commands import (
    breaking,
    execution,
    help as help_text,
    info,
    inspecting,
    misc,
    mutation,
    parsing,
    render,
    result,
    symbols,
)

REFERENCE = Path(__file__).resolve().parent / "reference" / "commands.json"

# The order CommandProcessor._register builds its table in.
GROUPS = (execution, breaking, inspecting, info, symbols, mutation, misc)

SPLIT_INPUTS = [
    "",
    ",",
    "  ",
    "a",
    "a,b",
    "a, b",
    " a , b ",
    ",",
    "a,,b",
    "a, , b",
    ",a",
    "a,",
    'a, "b,c", d',
    "a, 'b,c'",
    'a, "b\\"c", d',
    "a, 'b\\'c', d",
    "a, 'b,c",
    "a, (b,c",
    "a), b",
    "a, (b,(c,d)), e",
    "a, [b,{c,d}], e",
    "vm.deal(alice, 1 ether)",
    "vm.x(a, b)",
    "f(g(1, 2), h[3, 4], {k: 5})",
    '"", ""',
    "' '",
    "a, \u00e9, b",
    "0x1, 0x2",
    "x,(y,z)",
    "x,(y,z))",
    "(((a,b)))",
    'quote" , "',
    "a,\u001cb",
    "a, \u001c , b",
]

CALL_SHAPED = [
    "",
    "mstore(0x80, 1)",
    "mstore (",
    "mstore   (1)",
    "mstore",
    "(x)",
    "1foo(",
    "foo-bar(",
    "foo.bar(",
    "vm.warp(",
    "foo\n(",
    "foo\t(",
    "_f(",
    "f0(",
    "f (x)",
    " f(",
    "f",
    "f$(",
]

COMMAND_LIKE = [
    "",
    "bt",
    "bt ",
    " brekapoint 12 ",
    "a + b",
    "p.x",
    "m[k]",
    "b *0x108",
    "b Bank.sol:46",
    "b Bank.sol:46 if x",
    "b Bank.sol:46 if x > 1",
    "set $pc = 0x108",
    "sig withdraw(uint256)",
    "vm.warp(1)",
    "nonsense",
    "x/32xb 0x40",
    "info b",
    "help",
    "b -1",
    "b\t*0x1",
    "b\n*0x1",
    "b  name",
    "b $stack[0]",
    "b name!",
    "b \u00e9",
    "?",
    "h",
    "disas/r",
    "copy",
    "b a.b",
    "b a:b",
    "b a/b",
    "b a_b",
    "b a*b",
    "b a-b",
    "b a$b",
    "b a]b",
    "b a[b",
    "b 1",
    "bt\u001c",
    "b\u001c*0x1",
]

FIRST_LINES = [
    ("ValueError: boom\nsecond", 90),
    ("  RuntimeError: hi  ", 90),
    ("EvalError: \nnext", 90),
    ("no error", 90),
    ("OSError: cannot read 'x'", 90),
    ("Error: x", 90),
    ("XError: a\nb\nc", 90),
    ("valueerror: x", 90),
    ("ValueError: ValueError: x", 90),
    ("_PrivateError: x", 90),
    ("A1Error: x", 90),
    ("A Error: x", 90),
    ("A-Error: x", 90),
    ("Nested: inner\nValueError: second", 90),
    ("TooLong: " + "x" * 200, 90),
    ("x" * 89, 90),
    ("x" * 90, 90),
    ("x" * 91, 90),
    ("x" * 200, 90),
    ("  " + "x" * 100 + "  ", 90),
    ("\u00e9" * 100, 90),
    ("", 90),
    ("abc", 0),
    ("abcdef", 1),
    ("abcdef", 2),
    ("abcdef", 5),
    ("abcdef", 6),
    ("abcdef", 7),
    ("already short", 1000),
    ("\t\n RuntimeError: x \n ", 90),
    ("\u001c  ValueError: x  \u001f", 90),
    ("\u001c" * 5, 90),
]

SHARED_PREFIXES = [
    ("", ""),
    ("a", ""),
    ("", "a"),
    ("abc", "abc"),
    ("abc", "abd"),
    ("brekpoint", "break"),
    ("aaaa", "aaa"),
    ("\u00e9x", "\u00e9y"),
    ("same", "same"),
    ("set", "reset"),
]

RATIOS = [
    ("", ""),
    ("", "a"),
    ("a", ""),
    ("abc", "abc"),
    ("abc", "abd"),
    ("brekpoint", "break"),
    ("brekpoint", "print"),
    ("prnt", "parity"),
    ("continew", "continue"),
    ("aaba", "baaa"),
    ("baaa", "aaba"),
    ("aaa", "aaaa"),
    ("abcd", "abce"),
    ("set", "reset"),
    ("\u00e9", "e"),
    ("a b", "ab"),
    ("a" * 300, "a" * 300),
    ("a" * 300, "a" * 299 + "b"),
    ("ab" * 100 + "c", "ab" * 100 + "d"),
    ("a" * 200 + "xyz", "a" * 199 + "qxyz"),
    ("x" * 250, "y" * 250),
]

_RANDOM = random.Random(0xC0FFEE)
RATIOS += [
    (
        "".join(_RANDOM.choice("abcABC") for _ in range(_RANDOM.randint(1, 14))),
        "".join(_RANDOM.choice("abcABC") for _ in range(_RANDOM.randint(1, 14))),
    )
    for _ in range(60)
]

CLOSE_MATCHES = [
    ("brekpoint", None, 4, 0.55),
    ("prnt", None, 4, 0.55),
    ("p", None, 4, 0.55),
    ("", None, 4, 0.55),
    ("set", None, 4, 0.55),
    ("abc", ["abc", "abd", "xyz"], 3, 0.0),
    ("abc", ["abc", "abd", "xyz"], 1, 0.6),
    ("", ["", "a", "ab"], 4, 0.0),
    ("abc", ["abc", "abc"], 2, 0.55),
    ("abcd", ["abcde", "abce"], 4, 0.75),
    ("zzz", ["aaa", "bbb"], 4, 0.0),
    ("aaa", ["aaa", "aaa", "aaa"], 2, 0.5),
    ("abc", [], 4, 0.55),
    ("a" * 250, ["a" * 250, "a" * 249 + "b", "b" * 250], 4, 0.5),
]

DID_YOU_MEAN = [
    "brekpoint",
    "prnt",
    "continew",
    "bogusop",
    "x",
    "in",
    "stp",
    "watc",
    "set",
    "run",
    "p",
    "disas",
    "finishh",
    "loacl",
    "lst",
    "sinfo",
    "vmm",
    "tbreakk",
    "untill",
    "mutate",
    "copyy",
    "",
    "ab",
    "?",
    "deletee",
    "inf",
    "hepl",
    "quti",
    "exitt",
    "inspec",
]

CONVENIENCE = [
    "",
    "$pc",
    "$gas",
    "$gasused",
    "$pcx",
    "$sp",
    "$step",
    "$stepping",
    "$stacking",
    "$stack[0]",
    "$stack[07]",
    "$stack[12]",
    "$stack[]",
    "$stack[12",
    "$mem[0x40]",
    "$mem[0]",
    "$mem[0x]",
    "$mem[xyz]",
    "$mem[12abc]",
    "$storage[1]",
    "$storage[0xAB]",
    "$storage[0X40]",
    "$1",
    "$12",
    "$0",
    "$gas$pc",
    "$$pc",
    "$pc $gas $stack[2] $mem[0x40] $storage[1] $3",
    "p $pc + 1",
    "p $storage[1] + 1 ether",
    "$unknown",
    "$",
    "$ stack[0]",
    "\u00e9$pc",
    "x$stack[999999999999999999999999]y",
    "$mem[0xdeadBEEF]",
    "$storage[999999999999999999999999]",
]

RECOVER_AT = [
    "",
    "@",
    "@ x",
    "@/tmp/x",
    "@ a",
    "@no-such.hex",
    "x@y",
    'x@"y"',
    '@"x"',
    '"@x"',
    '"@a b"',
    '"@unterminated',
    '@"unterminated',
    'x@"a" @b',
    "@a@b",
    "run @x",
    "run @ x",
    'run "@x"',
    'run @"x"',
    'run @"C:\\Users\\x\\payload.hex"',
    "run @C:\\Users\\x\\payload.hex",
    "pre \"@quoted\" post @unquoted",
    "pre @unquoted post \"@quoted\"",
    "\t@tab",
    "@trail\tspace",
    "@a\u001cb",
    "\u001c@a",
]

ESCAPES = [
    "",
    "plain",
    "[bold]x[/bold]",
    "\\[escaped]",
    "[",
    "[]",
    "[/]",
    "[/bold]",
    "[#123]a[/#123]",
    "[1abc]",
    "[a]b]c]",
    "a[red]b[/red]c",
    "[[x]]",
    "[bold [x]",
    "[red",
    "[x][y]",
    "[A-Z][z9]",
    "[\u00e9]",
    "[bold]multi\nline[/bold]",
    "tag [/] close",
]

WORD_VALUES = [
    0,
    1,
    9,
    10,
    42,
    999,
    1000,
    1234567,
    2**32,
    2**64 - 1,
    2**64,
    2**64 + 1,
    2**80,
    2**128,
    2**255,
    2**256 - 1,
    0xDEADBEEF,
]


def verb_table() -> dict[str, object]:
    table: dict[str, object] = {}
    for group in GROUPS:
        for verb in group.VERBS:
            table[verb] = group.__name__.rsplit(".", 1)[-1]
    return table


def convenience_case(text: str) -> dict:
    matches = []
    for match in parsing._CONVENIENCE.finditer(text):
        token = match.group(1)
        if token.startswith("stack["):
            kind = "stack"
        elif token.startswith("mem["):
            kind = "mem"
        elif token.startswith("storage["):
            kind = "storage"
        elif token[0].isdigit():
            kind = "history"
        else:
            kind = token
        matches.append(
            {
                "start": len(text[: match.start()].encode("utf-8")),
                "end": len(text[: match.end()].encode("utf-8")),
                "text": match.group(0),
                "token": token,
                "kind": kind,
                "stack": match.group(2),
                "mem": match.group(3),
                "storage": match.group(4),
                "history": match.group(5),
            }
        )
    return {"input": text, "matches": matches}


def tokenise(value: str, root: str) -> str:
    """Replace the run's temporary directory with a stable token."""
    value = value.replace(root, "{root}")
    value = value.replace(root.replace("\\", "/"), "{root_fwd}")
    value = value.replace(root.replace("\\", ""), "{root_noslash}")
    return value


def expand_case(
    name: str,
    args: list[str],
    rest: str,
    files: dict[str, str],
    windows_only: bool = False,
) -> dict:
    """Run one @file case against a fresh fixture directory and record the result."""
    with tempfile.TemporaryDirectory(prefix="chasm-parity-") as root:
        for file_name, content in files.items():
            target = Path(root) / file_name
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
        actual_args = [
            arg.replace("{root}", root)
            .replace("{root_fwd}", root.replace("\\", "/"))
            .replace("{root_noslash}", root.replace("\\", ""))
            for arg in args
        ]
        actual_rest = (
            rest.replace("{root}", root)
            .replace("{root_fwd}", root.replace("\\", "/"))
            .replace("{root_noslash}", root.replace("\\", ""))
        )
        outcome = parsing.expand_file_args(actual_args, actual_rest)
    case: dict[str, object] = {
        "name": name,
        "args": args,
        "rest": rest,
        "files": files,
    }
    if windows_only:
        case["windows_only"] = True
    if isinstance(outcome, str):
        case["error"] = tokenise(outcome, root)
    else:
        case["result"] = [tokenise(value, root) for value in outcome]
    return case


def file_cases() -> list[dict]:
    payload = "  0xdeadbeef \n"
    return [
        expand_case(
            "plain",
            ["@{root_fwd}/payload.hex"],
            "@{root_fwd}/payload.hex",
            {"payload.hex": payload},
        ),
        expand_case(
            "quoted",
            ["@{root_fwd}/payload.hex"],
            '"@{root_fwd}/payload.hex"',
            {"payload.hex": payload},
        ),
        expand_case(
            "plain arguments pass through",
            ["7", "0x10"],
            "7 0x10",
            {},
        ),
        expand_case(
            "empty file",
            ["@{root_fwd}/empty.hex"],
            "@{root_fwd}/empty.hex",
            {"empty.hex": ""},
        ),
        expand_case(
            "crlf and surrounding whitespace are stripped",
            ["@{root_fwd}/crlf.hex"],
            "@{root_fwd}/crlf.hex",
            {"crlf.hex": " 0xaa\r\n0xbb \r\n"},
        ),
        expand_case(
            "whitespace only",
            ["@{root_fwd}/space.hex"],
            "@{root_fwd}/space.hex",
            {"space.hex": " \n\t "},
        ),
        expand_case(
            "information separators are stripped",
            ["@{root_fwd}/control.hex"],
            "@{root_fwd}/control.hex",
            {"control.hex": "\u001c 0xaa \u001f"},
        ),
        expand_case(
            "two files and a plain argument",
            ["@{root_fwd}/a.hex", "7", "@{root_fwd}/b.hex"],
            "@{root_fwd}/a.hex 7 @{root_fwd}/b.hex",
            {"a.hex": "0xaa\n", "b.hex": "0xbb\n"},
        ),
        expand_case(
            "missing relative file",
            ["@chasm-parity-missing.hex"],
            "@chasm-parity-missing.hex",
            {},
        ),
        expand_case(
            "bare at sign",
            ["@"],
            "@",
            {},
        ),
        expand_case(
            "argument with a space",
            ["@no such.hex"],
            "@no such.hex",
            {},
        ),
        expand_case(
            "missing absolute file",
            ["@{root_fwd}/missing.hex"],
            "@{root_fwd}/missing.hex",
            {},
        ),
        expand_case(
            "recovery falls back to the first at path in the line",
            ["@{root_fwd}/a.hex", "@chasm-parity-missing.hex"],
            "@{root_fwd}/a.hex @chasm-parity-missing.hex",
            {"a.hex": "0xaa\n"},
        ),
        expand_case(
            "windows backslashes eaten by shlex are recovered",
            ["@{root_noslash}payload.hex"],
            "@{root}\\payload.hex",
            {"payload.hex": payload},
            windows_only=True,
        ),
    ]


def main() -> None:
    verbs = verb_table()
    verb_list = list(verbs)

    payload = {
        "verbs": verb_list,
        "verb_groups": [
            {
                "module": group.__name__.rsplit(".", 1)[-1],
                "verbs": list(group.VERBS),
            }
            for group in GROUPS
        ],
        "split_top_level": [
            {"input": text, "parts": parsing._split_top_level(text)}
            for text in SPLIT_INPUTS
        ],
        "call_shaped": [
            {"input": text, "matches": parsing._CALL_SHAPED.match(text) is not None}
            for text in CALL_SHAPED
        ],
        "looks_like_a_command": [
            {"input": text, "matches": parsing._looks_like_a_command(text)}
            for text in COMMAND_LIKE
        ],
        "first_line": [
            {"input": text, "limit": limit, "output": parsing._first_line(text, limit)}
            for text, limit in FIRST_LINES
        ],
        "shared_prefix": [
            {"a": left, "b": right, "count": parsing._shared_prefix(left, right)}
            for left, right in SHARED_PREFIXES
        ],
        "sequence_ratios": [
            {
                "a": left,
                "b": right,
                # repr() keeps the exact double; serde_json's parser is a ULP off on
                # some long decimals, so the test parses this string with Rust's.
                "ratio": repr(difflib.SequenceMatcher(None, left, right).ratio()),
                "reverse_ratio": repr(
                    difflib.SequenceMatcher(None, right, left).ratio()
                ),
            }
            for left, right in RATIOS
        ],
        "close_matches": [
            {
                "word": word,
                "candidates": candidates if candidates is not None else verb_list,
                "n": n,
                "cutoff": cutoff,
                "matches": difflib.get_close_matches(
                    word, candidates if candidates is not None else verb_list, n, cutoff
                ),
            }
            for word, candidates, n, cutoff in CLOSE_MATCHES
        ],
        "did_you_mean": [
            {
                "verb": word,
                "suggestion": parsing._did_you_mean(word, verbs),
            }
            for word in DID_YOU_MEAN
        ],
        "convenience": [convenience_case(text) for text in CONVENIENCE],
        "recover_at_path": [
            {"input": text, "path": parsing._recover_at_path(text)}
            for text in RECOVER_AT
        ],
        "expand_file_args": file_cases(),
        "result_defaults": {
            "lines": [],
            "notice": None,
            "error": None,
            "resumed": False,
            "quit": False,
            "event": None,
            "mutated": False,
            "ok": True,
        },
        "escape": [
            {"input": text, "output": render._escape(text)} for text in ESCAPES
        ],
        "word": [
            {"value": str(value), "output": render._word(value)}
            for value in WORD_VALUES
        ],
        "help": {
            "summary": help_text.HELP_SUMMARY,
            "topics": [
                {"name": name, "text": text}
                for name, text in help_text.HELP_TOPICS.items()
            ],
        },
    }

    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    REFERENCE.write_text(
        json.dumps(payload, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"wrote {REFERENCE}")


if __name__ == "__main__":
    main()
