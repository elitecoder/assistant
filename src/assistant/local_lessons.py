"""Lessons saved while Assistant runs from a downloaded copy.

Download updates replace that copy, so the lessons tool saves Observer and
Strategist lessons to ~/.assistant/saved-lessons/<target>.md instead, and each
prompt reads them after the lessons that ship with Assistant.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

HEADING = re.compile(r"^## Lessons[ \t]*$", re.MULTILINE)
LESSON = re.compile(r"^<!--\s*lesson:", re.MULTILINE)


def path(target: str) -> Path:
    return Path(os.environ["HOME"]) / ".assistant" / "saved-lessons" / f"{target}.md"


def added_to(prompt: str, target: str) -> str:
    """`prompt` with the saved `target` lessons at the end of its Lessons
    section, or at its end when it has none."""
    try:
        saved = path(target).read_text()
    except FileNotFoundError:
        return prompt
    first = LESSON.search(saved)
    if not first:
        return prompt
    blocks = saved[first.start():].strip() + "\n"
    heading = HEADING.search(prompt)
    if not heading:
        return prompt.rstrip("\n") + "\n\n## Lessons\n\n" + blocks
    after = re.search(r"^## ", prompt[heading.end():], re.MULTILINE)
    end = heading.end() + after.start() if after else len(prompt)
    return prompt[:end].rstrip("\n") + "\n\n" + blocks + ("\n" + prompt[end:] if after else "")
