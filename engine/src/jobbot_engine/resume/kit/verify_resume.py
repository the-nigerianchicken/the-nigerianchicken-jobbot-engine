"""The built-in resume's checker, run beside the page: compiles it with tectonic and reads the PDF.

Prints a "FAIL: ..." line for each thing wrong and "RESULT: PASS" when nothing is, and leaves the PDF by the
.tex. Its words are the ones make.py looks for.
"""

from __future__ import annotations

import re
import subprocess
import sys
from itertools import pairwise
from pathlib import Path
from typing import Any

import pymupdf

# The most empty space below the last line, and how far past the right margin a line may reach, in points.
EMPTY = 45
PAST = 1.5


def opening(bullet: str) -> str:
    words = re.sub(r"\\[A-Za-z]+\{|[{}*]", "", bullet).split()
    return re.sub(r"\W", "", words[0]).lower() if words else ""


def main(tex: Path) -> list[str]:
    source = tex.read_text(encoding="utf-8")
    pdf = tex.with_suffix(".pdf")
    ran = subprocess.run(
        ["tectonic", "--chatter", "minimal", tex.name],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if ran.returncode != 0 or not pdf.exists():
        said = [x for x in ran.stderr.splitlines() if x.startswith("error")]
        return [f"FAIL: the page didn't compile: {(said or ['no reason given'])[0][:200]}"]
    fails: list[str] = []
    document: Any
    with pymupdf.open(pdf) as document:
        if document.page_count != 1:
            fails.append(f"FAIL: PDF is {document.page_count} pages (must be 1)")
        page = document[0]
        lines: list[tuple[list[float], str]] = [
            (line["bbox"], "".join(span["text"] for span in line["spans"]).strip())
            for block in page.get_text("dict")["blocks"]
            for line in block.get("lines", [])
        ]
        lines = [(box, text) for box, text in lines if text]
        if not lines:
            return ["FAIL: the page is empty"]
        # The page's own margin, which every side has: a line too wide is judged by it, not by itself.
        set_to = re.search(r"margin=([\d.]+)in", source)
        margin = float(set_to[1]) * 72 if set_to else min(box[0] for box, _ in lines)
        for box, text in lines:
            past = max(box[2] - (page.rect.width - margin), margin - box[0])
            if past > PAST:
                fix = "shorten this row or let it wrap"
                fails.append(f'FAIL: runs ~{past:.0f}pt off the right edge - {fix}: "{text[:80]}"')
        empty = page.rect.height - margin - max(box[3] for box, _ in lines)
        if document.page_count == 1 and empty > EMPTY:
            fails.append(f"FAIL: ~{empty:.0f}pt of empty space below last line (max {EMPTY}pt)")
    for items in re.findall(r"\\begin\{itemize\}(.*?)\\end\{itemize\}", source, re.S):
        words = [opening(b) for b in items.split("\\item ")[1:]]
        for one, two in pairwise(words):
            if one and one == two:
                fails.append(f'FAIL: two adjacent bullets both open with "{one}"')
    return fails


if __name__ == "__main__":
    found = main(Path(sys.argv[1]))
    print("\n".join(found) if found else "RESULT: PASS")
