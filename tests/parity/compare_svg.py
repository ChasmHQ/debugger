"""Compare Rich terminal SVGs without relying on segment boundaries or generated IDs.

The native compositor has cells, not Textual's segment metadata. Expand both SVGs
into visible glyphs and per-cell backgrounds; compare geometry, CSS, chrome, clips,
and font declarations as well. Nothing is fetched or rasterized.
"""
from __future__ import annotations

import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from rich.cells import get_character_cell_size

NS = {"s": "http://www.w3.org/2000/svg"}


def number(text: str) -> float:
    return round(float(text), 6)


def normalize(svg: str) -> dict:
    assert "@@" not in svg, "unexpanded template marker"
    root = ET.fromstring(svg)
    style_text = root.find("s:style", NS).text
    classes = {}
    for name, css in re.findall(r"\.([\w-]+)\s*\{([^}]+)\}", style_text):
        classes[name] = dict(part.strip().split(":", 1) for part in css.split(";") if ":" in part)
        classes[name] = {key: value.strip() for key, value in classes[name].items()}
    terminal = root.find("s:g[@clip-path]", NS)
    assert terminal is not None
    matrix = terminal.find("s:g", NS)
    assert matrix is not None
    width, height = [number(value) for value in root.attrib["viewBox"].split()[2:]]
    glyphs = []
    for node in matrix.findall("s:text", NS):
        text = "".join(node.itertext()).replace("\u00a0", " ")
        css = classes[node.attrib["class"]]
        # export_svg uses len(text), not cell_len, for textLength.
        assert math.isclose(float(node.attrib["textLength"]), len(text) * 12.2, abs_tol=0.002)
        x = float(node.attrib["x"]) / 12.2
        y = (float(node.attrib["y"]) - 20.0) / 24.4
        assert abs(x - round(x)) < 0.0002 and abs(y - round(y)) < 0.0002
        x, y = round(x), round(y)
        clip_line = int(node.attrib["clip-path"].rsplit("-", 1)[1][:-1])
        assert clip_line == y, "glyph uses a wrong row clip"
        for char in text:
            if char == "\n":
                continue
            cells = get_character_cell_size(char)
            if cells == 0:
                assert glyphs and glyphs[-1][1] == y
                glyphs[-1][2] += char
            elif char != " ":
                glyphs.append([x, y, char, sorted(css.items())])
            x += cells
    backgrounds = {}
    for node in terminal.findall("s:rect", NS):
        assert node.attrib["shape-rendering"] == "crispEdges"
        assert math.isclose(float(node.attrib["height"]), 24.65, abs_tol=0.002)
        x = float(node.attrib["x"]) / 12.2
        y = (float(node.attrib["y"]) - 1.5) / 24.4
        count = float(node.attrib["width"]) / 12.2
        assert abs(x - round(x)) < 0.0002 and abs(y - round(y)) < 0.0002
        assert abs(count - round(count)) < 0.0002
        for column in range(round(x), round(x) + round(count)):
            backgrounds[f"{column},{round(y)}"] = node.attrib["fill"]
    clips = []
    for clip in root.findall("s:defs/s:clipPath", NS):
        rect = clip.find("s:rect", NS)
        ident = "terminal" if clip.attrib["id"].endswith("clip-terminal") else clip.attrib["id"].rsplit("-line-", 1)[1]
        clips.append([ident, {k: number(v) for k, v in rect.attrib.items()}])
    chrome_rect = root.find("s:rect", NS)
    chrome_title = root.find("s:text", NS)
    chrome = {
        "rect": {k: number(v) if k in ("x", "y", "width", "height", "rx", "stroke-width") else v for k, v in chrome_rect.attrib.items()},
        "title": {k: v for k, v in chrome_title.attrib.items() if k != "class"},
        "text": chrome_title.text,
        "circles": [node.attrib for node in root.findall("s:g/s:circle", NS)],
    }
    fonts = re.findall(r"@font-face\s*\{.*?\}", style_text, re.S)
    matrix_style = classes[matrix.attrib["class"]]
    title_style = classes[chrome_title.attrib["class"]]
    return {"viewBox": [width, height], "transform": terminal.attrib["transform"], "glyphs": glyphs,
            "backgrounds": backgrounds, "clips": clips, "chrome": chrome, "fonts": fonts,
            "matrix_style": matrix_style, "title_style": title_style}


def compare(ours: str, expected: str) -> None:
    actual, reference = normalize(ours), normalize(expected)
    failures = []
    for key in reference:
        if actual[key] != reference[key]:
            if key in ("glyphs", "clips"):
                pairs = [(i, a, b) for i, (a, b) in enumerate(zip(actual[key], reference[key])) if a != b]
                failures.append(f"{key}: sizes {len(actual[key])}/{len(reference[key])}, first differences {pairs[:5]}")
            elif key == "backgrounds":
                keys = set(actual[key]) | set(reference[key])
                pairs = [(k, actual[key].get(k), reference[key].get(k)) for k in sorted(keys) if actual[key].get(k) != reference[key].get(k)]
                failures.append(f"backgrounds: {pairs[:10]}")
            else:
                failures.append(f"{key}: {actual[key]!r} != {reference[key]!r}")
    assert not failures, "\n".join(failures)


if __name__ == "__main__":
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    compare(request["actual"], request["expected"])
