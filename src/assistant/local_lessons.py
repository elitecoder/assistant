"""Your lessons for Assistant, kept as user state outside Assistant's code.

Assistant runs from a checkout or from a downloaded copy that each update
replaces, so in both modes the lessons tool saves Observer, Strategist, and
Assistant repo lessons to ~/.assistant/saved-lessons/<target>.md, and each
reader adds them after the lessons that ship with Assistant. No installer,
current or older, clears that folder, so your lessons survive updates and
rollbacks.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

HEADING = re.compile(r"^## Lessons[ \t]*$", re.MULTILINE)
LESSON = re.compile(r"^<!--\s*lesson:", re.MULTILINE)


def path(target: str) -> Path:
    return Path(os.environ["HOME"]) / ".assistant" / "saved-lessons" / f"{target}.md"


def blocks(target: str) -> str:
    """The lesson blocks in your `target` file, from its first lesson on, or
    "" when the file is missing or holds no lesson."""
    try:
        saved = path(target).read_text()
    except FileNotFoundError:
        return ""
    first = LESSON.search(saved)
    return saved[first.start():].strip() + "\n" if first else ""


def added_to(prompt: str, target: str) -> str:
    """`prompt` with your `target` lessons at the end of its Lessons section,
    or at its end when it has none."""
    lessons = blocks(target)
    if not lessons:
        return prompt
    heading = HEADING.search(prompt)
    if not heading:
        return prompt.rstrip("\n") + "\n\n## Lessons\n\n" + lessons
    after = re.search(r"^## ", prompt[heading.end():], re.MULTILINE)
    end = heading.end() + after.start() if after else len(prompt)
    return prompt[:end].rstrip("\n") + "\n\n" + lessons + ("\n" + prompt[end:] if after else "")
