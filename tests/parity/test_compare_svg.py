"""Check that the SVG comparison ignores segmentation, not image differences."""
from __future__ import annotations

import json
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from compare_svg import NS, compare


class SvgComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        reference = json.loads((Path(__file__).parent / "reference/tui_app.json").read_text(encoding="utf-8"))
        case = next(case for case in reference["cases"] if case["name"] == "screenshot_60x20")
        cls.svg = next(step["state"]["screenshots"][0]["svg"] for step in case["steps"] if step["state"].get("screenshots"))

    def test_ids_do_not_affect_the_image(self):
        compare(re.sub(r"terminal-\d+", "terminal-123", self.svg), self.svg)

    def test_split_text_runs_do_not_affect_the_image(self):
        root = ET.fromstring(self.svg)
        matrix = root.find("s:g[@clip-path]/s:g", NS)
        node = next(node for node in matrix if len(node.text or "") > 8 and "\n" not in node.text)
        first = node.text[0]
        rest = node.text[1:]
        other = ET.Element(node.tag, dict(node.attrib))
        other.text = rest
        other.attrib["x"] = str(float(node.attrib["x"]) + 12.2)
        other.attrib["textLength"] = str(12.2 * len(rest))
        node.text = first
        node.attrib["textLength"] = "12.2"
        matrix.insert(list(matrix).index(node) + 1, other)
        compare(ET.tostring(root, encoding="unicode"), self.svg)

    def test_changed_glyph_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace("Bank.deposit", "Bank.deposiX"), self.svg)

    def test_changed_fill_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace("fill: #98a84b", "fill: #98a84c"), self.svg)

    def test_changed_background_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace('fill="#272822"', 'fill="#272823"'), self.svg)

    def test_changed_text_length_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace('textLength="366"', 'textLength="365"'), self.svg)

    def test_changed_clip_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace('height="24.65"', 'height="24.6"'), self.svg)

    def test_changed_font_size_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace("font-size: 20px", "font-size: 21px"), self.svg)

    def test_changed_font_is_rejected(self):
        with self.assertRaises(AssertionError):
            compare(self.svg.replace('font-family: "Fira Code"', 'font-family: "Other Code"'), self.svg)


if __name__ == "__main__":
    unittest.main()
