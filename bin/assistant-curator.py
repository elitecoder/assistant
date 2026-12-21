#!/usr/bin/env python3
"""assistant-curator — lessons live in ~/.claude/CLAUDE.md.

A lesson is a rule. Stored as a markdown block inside the `## Lessons`
section of `~/.claude/CLAUDE.md`. Every Claude Code session auto-loads
CLAUDE.md, so any agent can read these without extra wiring.

Block format:

    <!-- lesson: <slug>, scope: <scope>, added: <YYYY-MM-DD> -->
    <rule — one paragraph that says when it applies and what to do>

A block may instead open with a bolded trigger line, then a blank line and
the rule. Both forms are read; `write` adds that line only when given
`--trigger`.

Subcommands:
    write    --rule R [--trigger T] [--scope S] [--slug S]
    list     [--scope S]
    rm       <slug>
    trim     interactive triage (open in $EDITOR)

There's no `why`, no `pinned`, no `use_count`, no `state`. A rule is a rule;
remove it when it's stale, edit it when it's wrong. Source of truth is the
markdown — `git diff ~/.claude/CLAUDE.md` is the audit log.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from assistant import local_lessons  # noqa: E402

HOME = Path(os.environ["HOME"])
SECTION_HEADING = "## Lessons"


def _project_blurb(name: str) -> str:
    """Descriptive text placed directly under the `## Lessons` heading of a
    fresh project rules file. Short — it names the project and the curator."""
    return (
        f"Project-scoped rules for {name}, managed by "
        "`assistant-curator.py write --target ...`. Each block is a rule that "
        "travels with this repo and applies to every session that reads a file "
        "matching this file's `paths:` glob.\n"
    )


def _project_preamble(name: str) -> str:
    """The path-scoped-rule frontmatter + H1 that must sit ABOVE the `## Lessons`
    section in a project rules file. Without the `paths:` frontmatter the file
    is never injected into session context, so a brand-new file gets this."""
    return (
        "---\n"
        "paths:\n"
        '  - "**/*"\n'
        "---\n\n"
        f"# {name} Lessons\n\n"
        "<!-- Rules below are managed by `assistant-curator.py write --target ...`. "
        "Keep the `## Lessons` heading — the curator uses it as the insert anchor. -->\n\n"
    )


# Lesson stores, picked by --target. Three flavors:
#
#   Session stores (no "repo" key) — loaded automatically by a running agent:
#     claude    → ~/.claude/CLAUDE.md — rules EVERY Claude Code session obeys.
#                 Personal behavior, never project-specific. Mirrored to the
#                 cross-machine memory repo.
#     assistant → a `## Lessons` section in the Observer batch prompt. The
#                 Observer loads that prompt every pulse, so a verdict-policy
#                 rule ("never send /cleanup to a session awaiting my review")
#                 takes effect with no extra wiring — and does NOT pollute
#                 CLAUDE.md, which every unrelated coding session loads.
#
#   User-state stores (in USER_STATE_TARGETS) — assistant (above), strategist,
#   and assistant-repo. Each has a file that ships with Assistant ("path") and your
#   file at ~/.assistant/saved-lessons/<target>.md. In a checkout and in a downloaded
#   copy alike, write and trim change only your file, rm never removes a
#   shipped lesson, and each reader adds your lessons after the shipped ones
#   (assistant-repo: the Slack session reads your file when it boots).
#
#   Project stores (have a "repo" key) — a path-scoped `.claude/rules/*.md` file
#   that lives INSIDE the project repo, so the rule applies to all users, all
#   machines, and travels with the code. After a write the rules file is staged
#   in that repo (best-effort, non-blocking, no commit). Project-scoped lessons
#   (archffp/firefly-platform specifics) belong here, NOT in CLAUDE.md where
#   they'd load for every unrelated session.
ASSISTANT_REPO = Path(__file__).resolve().parent.parent
FFP_REPO = HOME / "dev/firefly-platform"
ARCHFFP_REPO = HOME / "dev/architect-ffp"
TARGETS = {
    "claude": {
        "path": HOME / ".claude/CLAUDE.md",
        "scopes": {"global", "classification", "dashboard",
                   "scout", "memory", "security"},
        "default_scope": "global",
    },
    "assistant": {
        "path": ASSISTANT_REPO / "prompts/observer-batch-prompt.md",
        # Sub-domains of the Observer's verdict judgment.
        "scopes": {"verdict", "merge", "cleanup", "stranded", "general"},
        "default_scope": "general",
    },
    # Keel M6 — Plane 2 (design section 7): drafting-quality lessons injected
    # into the Strategist prompt ONLY. This is prose for the LLM drafter; it can
    # never gate or ungate an action. The step's class is fixed by the
    # deterministic planner and re-validated against the goal's playbook in
    # code (strategist.validate_draft), so no lesson here can widen the action
    # set — a structural test asserts the prose-cannot-gate invariant.
    "strategist": {
        "path": ASSISTANT_REPO / "prompts/strategist-draft-prompt.md",
        # Sub-domains of drafting quality (the playbook step classes + general).
        "scopes": {"research", "doc-draft", "pr-scaffold", "test-backfill",
                   "general"},
        "default_scope": "general",
    },
    "ffp": {
        "path": FFP_REPO / ".claude/rules/ffp-lessons.md",
        "scopes": {"squirrel", "ecs", "e2e", "ci", "jira", "ffp", "general"},
        "default_scope": "general",
        "repo": FFP_REPO,
        "blurb": _project_blurb("FFP / firefly-platform"),
        "preamble": _project_preamble("FFP / firefly-platform"),
    },
    "archffp": {
        "path": ARCHFFP_REPO / ".claude/rules/archffp-lessons.md",
        "scopes": {"pipeline", "cleanup", "ci", "eval", "archffp", "general"},
        "default_scope": "general",
        "repo": ARCHFFP_REPO,
        "blurb": _project_blurb("architect-ffp"),
        "preamble": _project_preamble("architect-ffp"),
    },
    "assistant-repo": {
        "path": ASSISTANT_REPO / ".claude/rules/assistant-lessons.md",
        "scopes": {"daemon", "pulse", "memory", "comms", "general"},
        "default_scope": "general",
    },
}
DEFAULT_TARGET = "claude"
# Stores whose lessons you add live in ~/.assistant/saved-lessons, outside
# Assistant's code, so updates and rollbacks never touch them; their readers add
# them to the shipped ones.
USER_STATE_TARGETS = ("assistant", "strategist", "assistant-repo")


def today():
    return datetime.now(timezone.utc).date().isoformat()


def slugify(text: str, n: int = 5) -> str:
    """Turn a trigger or a rule's opening into a short kebab-case slug. ~5 words max."""
    text = re.sub(r"[^a-zA-Z0-9 ]+", " ", text.lower()).strip()
    words = [w for w in text.split() if w][:n]
    return "-".join(words) or "lesson"


def read_store(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text()


def write_store(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def find_section_bounds(text: str) -> tuple[int, int] | None:
    """Return (start, end) char offsets of the lessons section body, or None."""
    m = re.search(rf"^{re.escape(SECTION_HEADING)}\s*$", text, re.MULTILINE)
    if not m:
        return None
    start = m.end()
    # End is either the next H2 or EOF.
    next_h2 = re.search(r"^## ", text[start:], re.MULTILINE)
    end = start + next_h2.start() if next_h2 else len(text)
    return (start, end)


def ensure_section(text: str, blurb: str | None = None,
                   preamble: str | None = None) -> str:
    """Append an empty `## Lessons` section if missing.

    `preamble` is content that must sit ABOVE the `## Lessons` heading when the
    store is brand-new — for project rules files that means the `paths:`
    frontmatter + H1, without which the file is never injected into session
    context. It is only used when `text` is empty (a fresh file); an existing
    file already has its own header and is left untouched above the section."""
    if find_section_bounds(text) is not None:
        return text
    blurb = blurb or (
        "Rules learned from past incidents. Each block is a rule. Edit / delete freely.\n"
        "Curator: `~/.claude/bin/assistant-curator.py write|trim|list`.\n"
    )
    if not text.strip() and preamble:
        return preamble + f"{SECTION_HEADING}\n\n{blurb}\n"
    sep = "" if text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + f"{SECTION_HEADING}\n\n{blurb}\n"


# Block format: HTML comment header, then the rule. A block may open with a
# **bolded trigger sentence** immediately followed by the rule body; a block
# with no bold opening is the rule alone. The block ends at the next
# `<!-- lesson:` header or the end of the section.
#
# Triggers may contain literal `*` (e.g. globs like `*.ips`), so the trigger
# ends at the FIRST `**` that is followed by either `\s` or punctuation —
# i.e. closing-bold, not opening-bold. Cheapest correct rule: split the
# block on `**`. Pieces are [pre, trigger, rule_continuation, ...]. Joining
# any extras back into the rule keeps embedded inline-bold inside the rule
# working correctly.
LESSON_HEADER_RE = re.compile(
    r"<!--\s*lesson:\s*(?P<slug>[a-z0-9\-]+),"
    r"\s*scope:\s*(?P<scope>[a-z0-9]+),"
    r"\s*added:\s*(?P<added>\d{4}-\d{2}-\d{2})\s*-->",
)


def iter_lessons(text: str):
    bounds = find_section_bounds(text)
    if bounds is None:
        return
    body = text[bounds[0]:bounds[1]]
    headers = list(LESSON_HEADER_RE.finditer(body))
    for i, h in enumerate(headers):
        next_start = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        block = body[h.start():next_start]
        # Strip the header line.
        try:
            after_header = block.split("-->\n", 1)[1]
        except IndexError:
            continue
        # Split on `**`. A bold opening gives ['', trigger, rule_rest...].
        parts = after_header.split("**")
        if len(parts) >= 3 and not parts[0].strip():
            trigger = parts[1].strip()
            # Re-join everything after the closing `**` of the trigger; wrap any
            # subsequent `**...**` pairs as inline bold by joining with `**`.
            rule = "**".join(parts[2:]).strip()
        else:
            trigger = ""
            rule = after_header.strip()
        yield {
            "slug": h.group("slug"),
            "scope": h.group("scope"),
            "added": h.group("added"),
            "trigger": trigger,
            "rule": rule,
            "body_offset": bounds[0] + h.start(),
            "body_end": bounds[0] + next_start,
        }


# A lesson's scope can betray that it's filed in the wrong store. The clearest
# signal: a project-specific scope sitting in a session store (claude/assistant)
# that — with project routing now available — belongs in a project store. Map
# the project-specific scope to the target that should own it.
SCOPE_HOME = {
    "ffp": "ffp",
    "squirrel": "ffp",
    "ecs": "ffp",
    "archffp": "archffp",
    "pipeline": "archffp",
    "eval": "archffp",
}
# The two session stores — a project-scoped lesson living in either is misrouted.
SESSION_TARGETS = {"claude", "assistant"}


def find_misrouted(targets: dict | None = None) -> list[dict]:
    """Return lessons whose current store disagrees with their scope's home.

    A lesson is misrouted when it lives in a session store (claude/assistant)
    but carries a project-specific scope that now has a dedicated project store.
    Each result names where it is and where it should go, so the audit can be
    acted on mechanically (write to `suggested_target`, rm from `current_target`).
    `shipped_in` names the file that ships with Assistant when the lesson is in
    one, which `rm` can't change; it's None for a lesson `rm` can remove."""
    targets = targets or TARGETS
    out: list[dict] = []
    for name in SESSION_TARGETS & set(targets):
        for path in _stores(name, targets):
            for L in iter_lessons(read_store(path)):
                home = SCOPE_HOME.get(L["scope"])
                if home and home != name and home in targets:
                    out.append({
                        "slug": L["slug"],
                        "scope": L["scope"],
                        "current_target": name,
                        "suggested_target": home,
                        "trigger": L["trigger"],
                        "shipped_in": _shown(path) if _ships_with_assistant(name, path) else None,
                    })
    return out


def cmd_audit(args) -> int:
    """Report lessons whose store disagrees with their scope's project home."""
    misrouted = find_misrouted()
    if not misrouted:
        print("no misrouted lessons — every project-scoped lesson is in its project store")
        return 0
    print(f"{len(misrouted)} misrouted lesson(s):")
    for m in misrouted:
        print(f"  [{m['scope']}] {m['slug']}: in {m['current_target']!r}, "
              f"belongs in {m['suggested_target']!r}")
        trigger_arg = "--trigger ... " if m["trigger"] else ""
        print(f"      → assistant-curator.py write --target {m['suggested_target']} "
              f"--scope {m['scope']} --slug {m['slug']} {trigger_arg}--rule ...")
        if m["shipped_in"]:
            print(f"      → it ships with Assistant, so remove it through a pull request "
                  f"to {m['shipped_in']}")
        else:
            print(f"      → assistant-curator.py rm {m['slug']} --target {m['current_target']}")
    return 0


def _store(name: str) -> Path:
    """The file `write` and `trim` change for the `name` lessons."""
    return local_lessons.path(name) if name in USER_STATE_TARGETS else TARGETS[name]["path"]


def _stores(name: str, targets: dict | None = None) -> list[Path]:
    """Every file that holds `name` lessons."""
    path = (targets or TARGETS)[name]["path"]
    return [path, local_lessons.path(name)] if name in USER_STATE_TARGETS else [path]


def _ships_with_assistant(name: str, path: Path) -> bool:
    """Whether `path` is the file that ships with Assistant for a user-state
    target, which the lessons tool reads but never changes."""
    return name in USER_STATE_TARGETS and path != local_lessons.path(name)


def _shown(path: Path) -> Path:
    """`path` relative to the Assistant repo when it's inside it, else as is."""
    try:
        return path.relative_to(ASSISTANT_REPO)
    except ValueError:
        return path


def cmd_write(args) -> int:
    tgt = TARGETS[args.target]
    path = _store(args.target)
    trigger = (args.trigger or "").strip()
    rule = args.rule.strip()
    if not rule:
        print("ERROR: --rule is required and non-empty.", file=sys.stderr)
        return 2
    default_scope = tgt["default_scope"]
    scope = args.scope or default_scope
    if scope not in tgt["scopes"]:
        print(
            f"ERROR: scope {scope!r} not valid for target {args.target!r}; "
            f"one of {sorted(tgt['scopes'])}",
            file=sys.stderr,
        )
        return 2
    named_by = trigger or rule
    slug = args.slug or slugify(f"{scope}-{named_by}" if scope != default_scope else named_by)
    added = getattr(args, "added", None) or today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", added):
        print(f"ERROR: --added must be YYYY-MM-DD, got {added!r}", file=sys.stderr)
        return 2

    path.parent.mkdir(parents=True, exist_ok=True)
    text = read_store(path)
    if path == tgt["path"]:
        text = ensure_section(text, tgt.get("blurb"), tgt.get("preamble"))
    else:
        text = ensure_section(text, preamble=f"# Your {args.target} lessons\n\n"
                              f"Kept outside Assistant's code, so updates keep them. "
                              f"Read after the lessons that ship in {tgt['path'].name}.\n\n")

    # Reject a slug already in any of this target's stores.
    for L in (L for p in _stores(args.target) for L in iter_lessons(read_store(p))):
        if L["slug"] == slug:
            print(f"ERROR: lesson slug {slug!r} already exists.", file=sys.stderr)
            return 2

    heading = f"**{trigger}**\n\n" if trigger else ""
    block = (
        f"<!-- lesson: {slug}, scope: {scope}, added: {added} -->\n"
        f"{heading}{rule}\n\n"
    )
    bounds = find_section_bounds(text)
    assert bounds is not None
    insert_at = bounds[1]
    before = text[:insert_at]
    gap = "" if before.endswith("\n\n") else ("\n" if before.endswith("\n") else "\n\n")
    new_text = before + gap + block + text[insert_at:]
    write_store(path, new_text)
    print(f"wrote lesson: {slug} → {path}")
    # Sync to the cross-machine memory repo. Only CLAUDE.md lessons are mirrored
    # there (the 'assistant' target lives in the Observer prompt, not CLAUDE.md).
    if args.target == "claude":
        _sync_to_memory_repo()
    # Project targets live inside a repo — stage the rules file only (no commit,
    # no push). The lesson travels with the code when the developer's next PR
    # includes the rules file. Auto-committing to main on repos that require
    # admin merge (e.g. firefly-platform) would bypass branch protection.
    if "repo" in tgt:
        _stage_lesson_in_repo(tgt["repo"], tgt["path"], slug)
    # Trigger a lesson audit after every write: check all stores for near-duplicates
    # and verbose lessons, propose merges/trims. Fire-and-forget — never blocks.
    _run_lesson_audit_async()
    return 0


def _stage_lesson_in_repo(repo_path: Path, rules_file: Path, slug: str) -> None:
    """Stage ONLY the rules file in its project repo — no commit, no push.

    Repos like firefly-platform require admin merge / branch protection; an
    auto-commit to main would bypass that. The lesson travels with the code when
    the developer's next PR naturally includes the staged rules file change.
    Best-effort: logs failures but never raises."""
    try:
        rel = str(rules_file.relative_to(repo_path))
    except ValueError:
        rel = str(rules_file)
    try:
        add = subprocess.run(
            ["git", "-C", str(repo_path), "add", rel],
            capture_output=True, text=True,
        )
        if add.returncode != 0:
            _audit(f"stage-lesson {slug}: git add failed: {add.stderr.strip()}")
            return
        _audit(f"stage-lesson {slug}: staged {rel} in {repo_path} (commit in your next PR)")
        print(f"  staged {rel} in {repo_path} — include in your next PR")
    except OSError as e:
        _audit(f"stage-lesson {slug}: {e}")


def _audit(msg: str) -> None:
    """One line to the Assistant's audit log. Never raises."""
    try:
        log = HOME / ".assistant" / "assistant-audit.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:
            f.write(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] "
                    f"assistant-curator: {msg}\n")
    except OSError:
        pass


def _sync_to_memory_repo() -> None:
    """Fire-and-forget push to the memory repo after a CLAUDE.md lesson write.

    Best-effort: imports the shared helper from bin/tools/ and never raises — a
    sync failure must not break `assistant-curator write`."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
        import memory_repo_sync  # noqa: PLC0415
        memory_repo_sync.sync_to_memory_repo("lesson")
    except Exception:  # noqa: BLE001
        pass


def _run_lesson_audit_async() -> None:
    """Spawn lesson-extractor --audit in the background after every lesson write.

    Checks all five stores for near-duplicates and verbose lessons; proposes
    merges/trims to proposals.jsonl for the user to confirm. Never blocks the
    caller — failures are swallowed and logged."""
    try:
        extractor = Path(__file__).resolve().parent / "lesson-extractor.py"
        if not extractor.exists():
            return
        subprocess.Popen(
            [sys.executable, str(extractor), "--audit"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:  # noqa: BLE001
        pass


def cmd_list(args) -> int:
    # List across both stores (or just one if --target given).
    names = [args.target] if args.target else list(TARGETS)
    total = 0
    for name, path in ((name, path) for name in names for path in _stores(name)):
        lessons = list(iter_lessons(read_store(path)))
        if args.scope:
            lessons = [L for L in lessons if L["scope"] == args.scope]
        if not lessons:
            continue
        print(f"[{name}] {path}")
        for L in lessons:
            print(f"  [{L['scope']:14}] {L['slug']:50} {L['added']}")
            first_line = (L["trigger"] or L["rule"]).split("\n", 1)[0]
            print(f"           {first_line[:90]}")
        total += len(lessons)
    if total == 0:
        print("(no lessons)")
    else:
        print(f"\n{total} lesson(s)")
    return 0


def cmd_rm(args) -> int:
    # Search every store; remove from whichever holds the slug. A lesson that
    # ships with Assistant isn't removed here: it changes through a pull request.
    names = [args.target] if args.target else list(TARGETS)
    shipped = None
    for name, path in ((name, path) for name in names for path in _stores(name)):
        text = read_store(path)
        match = next((L for L in iter_lessons(text) if L["slug"] == args.slug), None)
        if match is None:
            continue
        if _ships_with_assistant(name, path):
            shipped = shipped or path
            continue
        new_text = text[:match["body_offset"]] + text[match["body_end"]:]
        new_text = re.sub(r"\n{3,}", "\n\n", new_text)
        write_store(path, new_text)
        print(f"removed lesson: {args.slug} (from {name})")
        return 0
    if shipped is not None:
        print(f"ERROR: lesson {args.slug!r} ships with Assistant, so the lessons tool can't "
              f"remove it. Change it through a pull request to {_shown(shipped)}.", file=sys.stderr)
        return 2
    print(f"ERROR: no lesson with slug {args.slug!r}", file=sys.stderr)
    return 2


def cmd_trim(args) -> int:
    """Open the chosen store in $EDITOR. The user is the trim mechanism."""
    path = _store(args.target)
    editor = os.environ.get("EDITOR", "vi")
    print(f"opening {path} in {editor}...")
    print(f"(go to '{SECTION_HEADING}' section. Delete blocks you don't want anymore.)")
    os.execvp(editor, [editor, str(path)])


def main() -> int:
    ap = argparse.ArgumentParser(prog="assistant-curator")
    sub = ap.add_subparsers(dest="cmd", required=True)

    target_help = (
        "which lesson store: 'claude' (~/.claude/CLAUDE.md, every session); "
        "'assistant' (Observer prompt, orchestrator only), 'strategist' "
        "(Strategist prompt), or 'assistant-repo' (the Slack session in this "
        "repo), which save to ~/.assistant/saved-lessons/<target>.md; or a project "
        "store that lives in-repo and is staged in git: 'ffp' (firefly-platform), "
        "'archffp' (architect-ffp)")

    p_write = sub.add_parser("write", help="add a new lesson")
    p_write.add_argument("--trigger", default=None,
                         help="optional bolded line above the rule; omit it when "
                              "the rule says when it applies")
    p_write.add_argument("--rule", required=True)
    p_write.add_argument("--target", default=DEFAULT_TARGET, choices=sorted(TARGETS),
                         help=target_help)
    p_write.add_argument("--scope", default=None,
                         help="sub-domain within the target (see --target's allowed scopes)")
    p_write.add_argument("--slug", help="override the auto-generated slug")
    p_write.add_argument("--added", default=None,
                         help="override the added date (YYYY-MM-DD); used when "
                              "migrating an existing lesson to preserve its date")
    p_write.set_defaults(func=cmd_write)

    p_list = sub.add_parser("list", help="list lessons")
    p_list.add_argument("--target", default=None, choices=sorted(TARGETS),
                        help=target_help + " (default: both)")
    p_list.add_argument("--scope")
    p_list.set_defaults(func=cmd_list)

    p_rm = sub.add_parser("rm", help="remove a lesson by slug")
    p_rm.add_argument("slug")
    p_rm.add_argument("--target", default=None, choices=sorted(TARGETS),
                      help=target_help + " (default: search both)")
    p_rm.set_defaults(func=cmd_rm)

    p_trim = sub.add_parser("trim", help="open a lesson store in $EDITOR for triage")
    p_trim.add_argument("--target", default=DEFAULT_TARGET, choices=sorted(TARGETS),
                        help=target_help)
    p_trim.set_defaults(func=cmd_trim)

    p_audit = sub.add_parser(
        "audit", help="report project-scoped lessons living in the wrong store")
    p_audit.set_defaults(func=cmd_audit)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
