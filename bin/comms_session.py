"""comms_session — warm cmux Claude session manager for assistant-comms.

A persistent cmux workspace running `claude`, kept warm so inbound Slack
messages get seconds-fast replies instead of a ~46s cold `claude --print`. The
daemon (comms-listen.py) feeds each message to this session and reads the reply
back from the session transcript.

Context management: after each reply, measure context % from the transcript
usage block (comms_lib.read_context_tokens). At >=50% of the 1M window, send
`/clear`. Because all durable memory lives in conversation.jsonl, a /clear loses
nothing — the session reconstructs from disk on the next message.

This module splits cleanly:
  - PURE logic (registry r/w, transcript reply-extraction, should_clear,
    submission confirmation, prompt-box parsing, workspace liveness) —
    unit-tested, no cmux.
  - cmux I/O (spawn, submit, clear, liveness probes) — thin wrappers over the
    same RPC pattern pulse.py uses to drive Assistant. Validated live, not
    mocked.

Transport-agnostic: this file knows nothing about Slack vs any other transport.
The daemon composes the per-message feed string; this only manages the session.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import contextlib
import shlex
import sys
import threading
import time
from pathlib import Path
from typing import Any

import agent_session
import comms_lib

HOME = Path(os.environ["HOME"])
CLEAR_THRESHOLD = float(os.environ.get("COMMS_CLEAR_FRACTION", "0.5"))
# Droid transcripts carry NO usage/token block (verified live 2026-07-25 — only
# session_start/message/todo_state records), so the Claude usage-fraction path
# would peg should_clear() at False forever. Instead we proxy context growth by
# on-disk transcript size. The default approximates ~50% of the 1M-token window:
# a JSONL turn is roughly 4 bytes per context token once JSON framing + repeated
# content are counted, so ~500k tokens ≈ 2 MB. Env-overridable per box.
DROID_CLEAR_BYTES = int(os.environ.get("COMMS_DROID_CLEAR_BYTES", str(2_000_000)))
SESSION_TITLE = "assistant-comms (warm)"


def _instance_tag(paths: comms_lib.Paths) -> str:
    """A short stable discriminator for THIS comms instance, derived from its
    COMMS_HOME (via comms_dir). Two daemons with distinct COMMS_HOME — a second
    box, or a live-validation spawn — get distinct tags."""
    return hashlib.sha1(str(paths.comms_dir).encode()).hexdigest()[:6]


def warm_workspace_title(paths: comms_lib.Paths) -> str:
    """The cmux workspace name for this instance's warm session: the shared
    SESSION_TITLE plus this instance's tag. The machine-wide orphan scan
    (list_warm_workspaces) filters on this full title, so a failing instance
    can only ever sweep ITS OWN orphans and never closes another instance's
    healthy warm session (which carries a different tag). close_own_workspace's
    guard still matches on the SESSION_TITLE substring, so it keeps working for
    both tagged and any legacy untagged session."""
    return f"{SESSION_TITLE} #{_instance_tag(paths)}"


# The warm session's cwd = this repo checkout (its own code + boot prompt), NOT
# a hardcoded ~/dev/assistant — derive it from this file (bin/comms_session.py →
# repo root is parent-of-bin) so a checkout elsewhere still works.
REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCH_CWD = REPO_ROOT

# Semantic model tiers (Keel M8): resolve a TIER to the id the LIVE backend
# expects instead of hardcoding one provider's id shape. See model_tiers.py.
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
from assistant import local_lessons, model_tiers  # noqa: E402

# Pro mode's ledger is loaded only when Pro mode needs it, and the default mode types through the gate's own keys:
# the default mode never depends on `session_effects`, `effects` or `pointers` loading (see assistant.session_gate).
# The gate itself is imported without a `try`: if it can't load, the Slack service doesn't start, as on origin/main
# with any broken module, rather than starting a warm session it then can't type into.
from assistant import session_gate  # noqa: E402
session_effects = session_gate.effects

# Comms is a narrow conversational role — Sonnet, not the Opus the ~/.zprofile
# `claude` alias bakes in. We bypass the alias by invoking the binary at its
# full path with explicit flags; an alias only expands for the bare word
# `claude`, so this session must declare its OWN backend rather than assume
# whatever the ambient shell happens to carry (2026-09-05: comms_session was
# the one spawn site in this repo still hardcoding a Bedrock-shaped id,
# instead of going through model_tiers like pulse.py/strategist.py/
# lesson-extractor.py/narrate-brief.py already do — it broke the moment the
# operator's alias stopped defaulting to Bedrock).
# Unset: the pane runs `command claude`, a PATH lookup that reaches cmux's claude
# shim (its wrapper registers the session with cmux) and skips the shell alias.


def _resolve_warm_model_and_backend() -> tuple[str, str, bool]:
    """(model_id, backend, pinned) for the warm session's --model + explicit
    CLAUDE_CODE_USE_BEDROCK prefix — resolved FRESH on every call, not frozen
    at import. `comms-listen.py` is a long-lived daemon; freezing these as
    module constants meant a mid-run `claude-backend bedrock|sub` toggle was
    invisible until the daemon itself restarted (2026-09-05 review finding).

    `pinned=True` means COMMS_MODEL is an explicit operator override. In that
    case the caller must NOT also declare CLAUDE_CODE_USE_BEDROCK: an operator
    pinning a specific id already knows which backend it targets, and
    auto-declaring a flag from ambient detection could contradict that pin
    (e.g. COMMS_MODEL set to a Bedrock id on a box whose zprofile currently
    reads non-Bedrock) — worse than the pre-fix ambient-inheritance behavior
    the override previously fell back to (2026-09-05 review finding)."""
    override = os.environ.get("COMMS_MODEL")
    if override:
        return override, model_tiers.provider(), True
    backend = model_tiers.provider()
    return model_tiers.model_for("balanced", long_context=True), backend, False


def warm_session_model_is_current(paths: comms_lib.Paths, sess: dict) -> bool:
    """True if an alive warm session was spawned with the model id the CURRENT
    backend resolves to.

    A warm session is long-lived and kept alive by ref across daemon restarts
    (ensure_warm_session), so its model id is fixed at spawn time. A
    `claude-backend bedrock|sub` toggle AFTER spawn changes what
    _resolve_warm_model_and_backend returns, but the running session keeps the
    OLD provider's id — e.g. a Bedrock `us.anthropic.claude-sonnet-4-6[1m]`
    still running after the box switched to direct Anthropic (observed
    2026-09-16). Comparing the recorded id to the freshly resolved one lets the
    caller respawn on the correct id.

    A copilot session records the comms Copilot model it started with and is
    current while that matches. A droid session has no id, so it is always
    current. A pre-upgrade session with no recorded model reads
    as NOT current, so it respawns once onto the tracked id."""
    if (sess.get("agent") or agent_session.CLAUDE) == agent_session.COPILOT:
        return (sess.get("model") or "") == agent_session.copilot_model("comms")
    if (sess.get("agent") or agent_session.CLAUDE) != agent_session.CLAUDE:
        return True
    want, _backend, _pinned = _resolve_warm_model_and_backend()
    return sess.get("model") == want


def warm_session_alias_is_current(sess: dict) -> bool:
    """True unless a live claude warm session started with a different alias
    than agent_session.claude_alias() names now. A session with no recorded
    alias started with ``claude``."""
    if (sess.get("agent") or agent_session.CLAUDE) != agent_session.CLAUDE:
        return True
    return (sess.get("alias") or agent_session.CLAUDE) == agent_session.claude_alias()


def warm_session_folder_is_current(sess: dict) -> bool:
    """True unless the session started in another code folder than this one,
    as after a download update moves Assistant to a new folder. A record with
    no folder counts as current."""
    cwd = sess.get("cwd")
    return not cwd or Path(cwd).resolve() == DISPATCH_CWD


def picked_warm_agent() -> str:
    """The agent the Slack session should run (agent_session.warm_session_agent)."""
    return agent_session.warm_session_agent()


def warm_session_agent_is_current(sess: dict) -> bool:
    """True when a live warm session runs the agent the user picks now, or the
    newly picked agent can't start (a live session beats one that won't come
    up); False after `assistant-llm.py set <agent>` switched to one that can."""
    picked = picked_warm_agent()
    if (sess.get("agent") or agent_session.CLAUDE) == picked:
        return True
    return not agent_session.agent_available(picked)


def _positive_int_env(name: str, default: int) -> int:
    """Env override parsed as a positive int, falling back to ``default`` on a
    missing/malformed/non-positive value. A bad tunable must never crash the
    daemon at import — it degrades to the safe default instead."""
    try:
        value = int(os.environ[name])
    except (KeyError, ValueError):
        return default
    return value if value > 0 else default


# Boot-screen readiness budget: how many poll iterations (~1s each) to wait for
# the ready marker before giving up on a spawn. A cold Claude-on-Bedrock launch
# (plus the login-shell nvm preamble) can render its banner well past the old
# 30-poll window, so the budget is generous and env-overridable. Each poll also
# answers the first-launch trust prompt if it is showing (see await_ready), so a
# slow boot no longer stalls. This is a ceiling: a healthy boot breaks out as
# soon as the marker appears.
READY_ATTEMPTS = _positive_int_env("COMMS_READY_ATTEMPTS", 90)

# The boot banner is the first thing Claude paints, before the prompt box exists,
# and keys typed that early can be lost. After the banner, wait up to this many
# seconds for the bottom status bar — the sign the prompt box is drawn.
INPUT_READY_SEC = _positive_int_env("COMMS_INPUT_READY_SEC", 15)
_INPUT_READY_RE = {agent_session.CLAUDE: re.compile(r"⏵⏵ bypass permissions on"),
                   agent_session.COPILOT: agent_session.ready_re(agent_session.COPILOT)}
# Agents whose warm session is cleared by a lossless respawn (no in-place
# /clear), and whose context is measured by transcript size (no usage block).
_RESPAWN_TO_CLEAR = (agent_session.DROID, agent_session.COPILOT)

# Every prompt the daemon types is confirmed against the transcript. Enter can be
# lost or turn into a newline (2026-09-27: a boot prompt and a Slack message sat
# typed in the box for two hours), so up to SUBMIT_ATTEMPTS Enters are tried,
# waiting SUBMIT_WAIT_SEC after each for the transcript to record the prompt.
SUBMIT_ATTEMPTS = _positive_int_env("COMMS_SUBMIT_ATTEMPTS", 3)
SUBMIT_WAIT_SEC = _positive_int_env("COMMS_SUBMIT_WAIT_SEC", 15)
# Copilot records a prompt typed during a turn only when that turn ends, so
# while its screen shows the turn still running and the box took the text,
# confirmation waits up to this long.
BUSY_WAIT_SEC = _positive_int_env("COMMS_BUSY_WAIT_SEC", 900)

# How many times to look at a workspace cmux didn't answer about, and how long to
# wait between looks, before calling its state unknown.
LIVENESS_ATTEMPTS = _positive_int_env("COMMS_LIVENESS_ATTEMPTS", 3)
LIVENESS_RETRY_SEC = _positive_int_env("COMMS_LIVENESS_RETRY_SEC", 3)


# --------------------------------------------------------------------------- registry (pure)

def session_registry_path(paths: comms_lib.Paths) -> Path:
    return paths.comms_dir / "session.json"


def read_session(paths: comms_lib.Paths) -> dict[str, Any] | None:
    p = session_registry_path(paths)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return None


def write_session(paths: comms_lib.Paths, ws_ref: str, surface_ref: str,
                  cwd: str, transcript_path: str | None,
                  agent: str | None = None, clock=None,
                  model: str | None = None, alias: str | None = None) -> None:
    """Persist the warm-session registry. `agent` records which provider owns
    the session so post-restart reads pick the right transcript root + schema.
    `model` records the exact model id the session was spawned with, so
    ensure_warm_session can respawn it when a `claude-backend bedrock|sub`
    toggle changes the resolved id out from under a still-alive session.
    agent=None / model=None mean "preserve the persisted value" — used by the
    transcript-refresh call path, which must NOT silently reset a droid session
    to claude or drop the recorded model; each reuses the prior record's value.
    `alias` records the claude alias the session started with; None preserves
    it the same way."""
    paths.comms_dir.mkdir(parents=True, exist_ok=True)
    if agent is None or model is None or alias is None:
        prior = read_session(paths) or {}
        if agent is None:
            agent = prior.get("agent") or agent_session.CLAUDE
        if model is None:
            model = prior.get("model")
        if alias is None:
            alias = prior.get("alias")
    rec = {
        "ws_ref": ws_ref,
        "surface_ref": surface_ref,
        "cwd": cwd,
        "transcript_path": transcript_path,
        "agent": agent,
        "model": model,
        "alias": alias,
        "spawned_ts": (clock() if clock else int(time.time())),
    }
    p = session_registry_path(paths)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=2))
    os.replace(tmp, p)


def clear_session_registry(paths: comms_lib.Paths) -> None:
    p = session_registry_path(paths)
    if p.exists():
        p.unlink()


# --------------------------------------------------------------------------- transcript (pure)

def project_dir_for_cwd(cwd: str, agent: str = agent_session.CLAUDE) -> Path:
    """Per-cwd transcript dir a warm `agent` session writes into. Claude:
    ~/.claude/projects/<slug>; Droid: ~/.factory/sessions/<slug>. Delegates to
    agent_session.confirm_dir (the single source of truth for both roots and
    slugs), rooted at this module's HOME so a tmp-home test resolves against
    its own tree."""
    return agent_session.confirm_dir(agent, cwd, home=HOME)


def last_assistant_text(transcript_path: str | Path) -> str | None:
    """Extract the most recent assistant turn's text content from a transcript.
    Returns None if there is no assistant turn yet. Schema-agnostic: the role is
    resolved via agent_session.record_role, which normalizes both the Claude
    (type=="assistant") and Droid (type=="message" + message.role) schemas; the
    content-block shape is identical across agents."""
    p = Path(transcript_path)
    if not p.exists():
        return None
    last_text: str | None = None
    with open(p) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if agent_session.record_role(rec) != "assistant":
                continue
            content = agent_session.record_content(rec)
            if isinstance(content, str):
                if content:  # Copilot's tool-request turns carry "" (Claude's never do)
                    last_text = content
            elif isinstance(content, list):
                parts = [
                    c.get("text", "") for c in content
                    if isinstance(c, dict) and c.get("type") == "text"
                ]
                joined = "".join(parts).strip()
                if joined:
                    last_text = joined
    return last_text


def should_clear(transcript_path: str | Path,
                 threshold: float = CLEAR_THRESHOLD,
                 agent: str = agent_session.CLAUDE,
                 droid_clear_bytes: int = DROID_CLEAR_BYTES) -> bool:
    """True when the warm session's context has grown enough to warrant a clear.

    claude: use the per-turn usage block Claude Code records — live context
    fraction >= threshold (default 50% of the 1M window).

    droid: Droid transcripts have NO usage block, so read_context_tokens returns
    None and the fraction path would be perpetually False. Proxy with on-disk
    transcript size instead: >= droid_clear_bytes (COMMS_DROID_CLEAR_BYTES,
    default ~2 MB ≈ 50% window). Deterministic and unit-testable; the "clear" it
    triggers is a lossless respawn (durable memory lives in conversation.jsonl).

    copilot: the last session.usage_record's share of maxPromptTokens >=
    threshold; the size proxy only when no usage is recorded yet."""
    if agent == agent_session.COPILOT:
        fraction = agent_session.copilot_context_fraction(transcript_path)
        if fraction is not None:
            return fraction >= threshold
    if agent in _RESPAWN_TO_CLEAR:
        p = Path(transcript_path)
        return p.exists() and p.stat().st_size >= droid_clear_bytes
    tokens = comms_lib.read_context_tokens(transcript_path)
    return comms_lib.context_fraction(tokens) >= threshold


# --------------------------------------------------------------------------- submission (pure)

_RULE_RE = re.compile(r"^\s*─{8,}\s*$")
_WS_RE = re.compile(r"\s+")


def input_box_text(screen: str, agent: str | None = None) -> str | None:
    """The text in Claude's prompt box, or None when the screen shows no box.

    The box is the region between the last two horizontal rules, and its first
    line starts with ❯. Earlier prompts in the scrollback also start with ❯ but
    aren't fenced by rules, so they never match. Wrapped lines are joined."""
    lines = screen.splitlines()
    if agent == agent_session.COPILOT:
        return _copilot_box_text(lines)
    rules = [i for i, line in enumerate(lines) if _RULE_RE.match(line)]
    tops = [] if agent else [i for i, line in enumerate(lines) if line.lstrip().startswith("╻")]
    if len(rules) < 2 and agent == agent_session.CLAUDE:
        return None
    if len(rules) < 2 or (tops and tops[-1] > rules[-1]):
        copilot = _copilot_box_text(lines)
        if copilot is not None or len(rules) < 2:
            return copilot
    body = lines[rules[-2] + 1:rules[-1]]
    if not body or not body[0].lstrip().startswith("❯"):
        return None
    first = body[0].lstrip()[1:]
    return " ".join(part.strip() for part in [first, *body[1:]]).strip()


def _copilot_box_text(lines: list[str]) -> str | None:
    """Copilot's prompt box: the ┃ lines between the last ╻ top edge and the
    ╹ bottom edge after it."""
    tops = [i for i, line in enumerate(lines) if line.lstrip().startswith("╻")]
    if not tops:
        return None
    top = tops[-1]
    bottom = next((i for i in range(top + 1, len(lines))
                   if lines[i].lstrip().startswith("╹")), None)
    if bottom is None:
        return None
    if not any(line.lstrip().startswith("┃") for line in lines[top + 1:bottom]):
        return None
    body = [line.strip().lstrip("┃").strip() for line in lines[top + 1:bottom]]
    return " ".join(part for part in body if part).strip()


def box_has_marker(box: str | None, marker: str) -> bool:
    """True if the prompt box shows the daemon's marker, compared without
    whitespace so a line wrap inside it still matches."""
    return bool(box) and _WS_RE.sub("", marker) in _WS_RE.sub("", box)


def box_holds(box: str | None, marker: str) -> bool:
    """True if the prompt box still holds text the daemon just typed: its
    marker, or a collapsed paste (Claude folds long typed text into one)."""
    return box_has_marker(box, marker) or bool(box) and "[Pasted text" in box


def _prompt_text(rec: dict) -> str | None:
    """The prompt text of a submitted user turn or a prompt queued while the
    session was busy; None for every other record, including tool results."""
    if rec.get("type") == "queue-operation":
        content = rec.get("content")
        return content if isinstance(content, str) else None
    if agent_session.record_role(rec) != "user":
        return None
    content = agent_session.record_content(rec)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text")
    return None


def transcript_has_submission(path: str | Path, marker: str) -> bool:
    """True if the transcript at `path` records a prompt containing `marker`.

    Headless `claude -p` transcripts never count: the proofgate Stop hook runs
    one in this cwd after every warm turn, and it quotes the warm session's
    prompts back. Queued-prompt records carry no entrypoint, and a headless run
    can write one before any record that does, so a queued prompt counts only
    once the transcript's first entrypoint shows an interactive session.

    The whole file is searched. Claude Code writes several hundred KB of
    records right after each prompt, so a prompt can be far from the end
    within a second of being submitted."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return False
    queued = False
    for rec in _records_containing(data, marker.encode()):
        text = _prompt_text(rec)
        if rec.get("entrypoint") == "sdk-cli" or not (text and marker in text):
            continue
        if rec.get("type") != "queue-operation":
            return True
        queued = True
    return queued and _first_entrypoint(data) not in (None, "sdk-cli")


def _records_containing(data: bytes, needle: bytes):
    """Each JSON object record in `data` whose line contains `needle`."""
    hit = data.find(needle)
    while hit != -1:
        start = data.rfind(b"\n", 0, hit) + 1
        end = data.find(b"\n", hit)
        end = len(data) if end == -1 else end
        try:
            rec = json.loads(data[start:end].decode("utf-8", "replace"))
        except json.JSONDecodeError:
            rec = None
        if isinstance(rec, dict):
            yield rec
        hit = data.find(needle, end)


def _first_entrypoint(data: bytes) -> str | None:
    return next((rec["entrypoint"] for rec in _records_containing(data, b'"entrypoint"')
                 if isinstance(rec.get("entrypoint"), str)), None)


def find_submission(project_dir: Path, marker: str, since: float,
                    agent: str = agent_session.CLAUDE,
                    cwd: str | None = None) -> str | None:
    """Path of the newest transcript in `project_dir` changed at or after
    `since` that records a prompt containing `marker`, or None.

    Searches instead of trusting a remembered path, so a session that was
    cleared, resumed, or bound to the wrong file is found again. Subagent
    transcripts are skipped. Copilot has no per-cwd folder, so its candidates
    are the Copilot sessions whose cwd is `cwd`."""
    if agent == agent_session.COPILOT and cwd:
        files = agent_session.copilot_transcripts(cwd, home=HOME, since=since)
    elif project_dir.is_dir():
        files = project_dir.rglob("*.jsonl")
    else:
        return None
    candidates = []
    for p in files:
        if "subagents" in p.parts:
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if mtime >= since:
            candidates.append((mtime, p))
    for _mtime, p in sorted(candidates, reverse=True):
        if transcript_has_submission(p, marker):
            return str(p)
    return None


def submit_until_confirmed(send_text, press_enter, read_box, confirmed, marker: str,
                           attempts: int = SUBMIT_ATTEMPTS,
                           wait_sec: float = SUBMIT_WAIT_SEC,
                           sleep=time.sleep, clock=time.monotonic,
                           busy=lambda: False, busy_wait_sec: float = BUSY_WAIT_SEC,
                           enter_only: bool = False) -> bool:
    """Type a prompt once, press Enter, and wait until `confirmed()` sees it in
    the transcript. Returns whether it did.

    If confirmation doesn't come and the box still holds the daemon's marker —
    Enter was lost or became a newline — press Enter again, up to `attempts`
    presses in all. The text is never retyped and Enter is never pressed on a
    box that doesn't hold the marker, so a retry can't double-send a prompt or
    submit someone else's half-typed input. A prompt an earlier try already
    got recorded isn't typed again, and one an earlier try left sitting in the
    box only gets its Enter. While `busy()` and the box no longer holds the
    marker, confirmation waits up to `busy_wait_sec` more. All I/O is
    injected.

    `enter_only` is for a message already typed: nothing is typed, and Enter is
    pressed only while a read of the box made right then shows this message's own
    marker (a collapsed paste doesn't count), so the owner's own half-typed text
    is never submitted. When the box doesn't show it, nothing is pressed and it
    returns False."""
    if confirmed():
        return True
    # Only this prompt's own marker counts here: an old collapsed paste in the
    # box says nothing about whether this text was typed.
    if not box_has_marker(read_box(), marker):
        if enter_only:
            return False
        send_text()
        sleep(0.5)
    press_enter()
    holds = box_has_marker if enter_only else box_holds
    for attempt in range(attempts):
        deadline = clock() + wait_sec
        while clock() < deadline:
            if confirmed():
                return True
            sleep(1)
        if attempt + 1 < attempts and holds(read_box(), marker):
            press_enter()
    deadline = clock() + busy_wait_sec
    while clock() < deadline and busy() and not holds(read_box(), marker):
        if confirmed():
            return True
        sleep(2)
    return confirmed()


def boot_instruction(boot_prompt: Path, nonce: str) -> str:
    """The prompt that boots a warm session. The nonce makes each boot's text
    unique, so confirmation can't match an earlier session's boot turn. When
    your assistant-repo lessons file holds a lesson, the session reads it too.
    An unreadable lessons file boots with the plain text."""
    lessons = ""
    try:
        held = local_lessons.blocks("assistant-repo")
    except (OSError, UnicodeDecodeError):
        held = ""
    if held:
        lessons = f" Then read {local_lessons.path('assistant-repo')} and obey every rule in it."
    return f"Read {boot_prompt} in full and execute every instruction in it.{lessons} [boot {nonce}]"


# --------------------------------------------------------------------------- liveness (pure)

ALIVE = "alive"
GONE = "gone"
UNKNOWN = "unknown"

# What cmux prints for a workspace ref it doesn't know. Every other failure — a
# refused socket connection, a timeout — means cmux didn't answer, which says
# nothing about the workspace (2026-09-27: a napping cmux refused connections
# for up to two hours, and each refusal used to close a healthy warm session).
_MISSING_WORKSPACE_MARKERS = ("invalid_params", "Missing or invalid workspace")


def classify_tree_result(rc: int, err: str) -> str:
    """ALIVE, GONE, or UNKNOWN for one `cmux tree --workspace` result."""
    if rc == 0:
        return ALIVE
    if any(m in (err or "") for m in _MISSING_WORKSPACE_MARKERS):
        return GONE
    return UNKNOWN


def ref_listed(text: str, ws_ref: str) -> bool:
    """True if `ws_ref` appears as a whole ref in `text`, so workspace:25
    doesn't match workspace:258."""
    return re.search(rf"{re.escape(ws_ref)}(?!\d)", text) is not None


def resolve_workspace_state(probe, attempts: int = LIVENESS_ATTEMPTS,
                            retry_sec: float = LIVENESS_RETRY_SEC,
                            sleep=time.sleep) -> str:
    """Run `probe` until it returns ALIVE or GONE, waiting `retry_sec` between
    tries; UNKNOWN if cmux never gives an answer. Short cmux blips clear within
    a few seconds, so one retry saves a session a single failed look would
    have closed."""
    for attempt in range(attempts):
        state = probe()
        if state != UNKNOWN:
            return state
        if attempt + 1 < attempts:
            sleep(retry_sec)
    return UNKNOWN


# --------------------------------------------------------------------------- cmux I/O (live)
#
# Same RPC pattern pulse.py uses. Kept thin; validated live, not mocked.

def _cmux_rpc(paths: comms_lib.Paths, method: str, params: dict, timeout: int = 15) -> dict | None:  # pragma: no cover - live cmux I/O
    rc, out, _ = comms_lib.run_cmd(
        [str(paths.cmux_bin), "rpc", method, json.dumps(params)], timeout=timeout)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _surface_read_text(paths: comms_lib.Paths, surface_ref: str, lines: int = 200) -> str:  # pragma: no cover - live cmux I/O
    d = _cmux_rpc(paths, "surface.read_text", {"surface_id": surface_ref, "lines": lines})
    if not d or d.get("surface_ref") != surface_ref:
        return ""
    return d.get("text", "") or ""


def list_workspaces_all_windows(paths: comms_lib.Paths, run=None) -> str | None:
    """`list-workspaces` text for every cmux window, joined; None when cmux
    can't list the windows or any one of them. A bare `list-workspaces` shows
    only the caller's window, and the daemon has no caller, so cmux answers for
    the focused window: on 2026-11-21 a live warm session in another window
    looked gone, was respawned, and was never closed. `run` defaults to
    comms_lib.run_cmd."""
    run = run or comms_lib.run_cmd
    rc, out, _ = run([str(paths.cmux_bin), "list-windows", "--json"], timeout=10)
    if rc != 0:
        return None
    try:
        window_ids = [w["id"] for w in json.loads(out)]
    except (ValueError, KeyError, TypeError):
        return None
    listings = []
    for window_id in window_ids:
        rc, out, _ = run([str(paths.cmux_bin), "list-workspaces", "--window", window_id],
                         timeout=10)
        if rc != 0:
            return None
        listings.append(out)
    return "\n".join(listings)


def probe_workspace(paths: comms_lib.Paths, ws_ref: str, run=None) -> str:
    """One look at a workspace. When `tree` fails without saying the ref is
    unknown, a successful list of every window's workspaces still settles it; if
    that fails too, the answer is UNKNOWN. `run` defaults to comms_lib.run_cmd."""
    run = run or comms_lib.run_cmd
    rc, _, err = run([str(paths.cmux_bin), "tree", "--workspace", ws_ref, "--json"], timeout=10)
    state = classify_tree_result(rc, err)
    if state != UNKNOWN:
        return state
    out = list_workspaces_all_windows(paths, run)
    if out is None:
        return UNKNOWN
    return ALIVE if ref_listed(out, ws_ref) else GONE


def workspace_state(paths: comms_lib.Paths, ws_ref: str) -> str:
    """ALIVE, GONE, or UNKNOWN (cmux didn't answer) for a warm workspace."""
    return resolve_workspace_state(lambda: probe_workspace(paths, ws_ref))


def close_own_workspace(paths: comms_lib.Paths, ws_ref: str, log=lambda m: None) -> None:
    """Close a warm workspace THIS daemon spawned (tracked in session.json).

    Scope of the 2026-05-26 close-workspace ban: automation must never close a
    workspace that could hold USER WORK (ws:97/ws:99 were live agents killed
    mid-task). This call site is the deliberate, narrow exception — it closes
    ONLY comms's own throwaway warm session, and ONLY after verifying the target
    is titled SESSION_TITLE ("assistant-comms (warm)"). User work never carries
    that title, so this can never touch it. Without this, every respawn (daemon
    restart, dead session) leaks a live Claude process — 6 piled up during
    2026-06-05 testing.

    test_no_close_workspace.py allowlists exactly this one guarded invocation and
    still bans every other close-workspace call in production code."""
    out = list_workspaces_all_windows(paths)
    if out is None:
        return
    listed = [line for line in out.splitlines() if ref_listed(line, ws_ref)]
    if not listed:
        log(f"skip close {ws_ref}: already gone")
        return
    # Title guard: only ever close our own warm session, never an arbitrary ref.
    if not any(SESSION_TITLE in line for line in listed):
        log(f"skip close {ws_ref}: not a '{SESSION_TITLE}' workspace (ref reissued?)")
        return
    argv = [str(paths.cmux_bin), "close-workspace", "--workspace", ws_ref]
    rc, _, err = comms_lib.run_cmd(argv, timeout=15)
    if rc != 0 and "confirmation_required" in err:
        # cmux 0.65 won't close a workspace with a running process unless forced.
        rc, _, err = comms_lib.run_cmd([*argv, "--force"], timeout=15)
    log(f"closed prior warm workspace {ws_ref}" if rc == 0
        else f"close {ws_ref} rc={rc}: {err.strip()[:120]}")


# --------------------------------------------------------------------------- recorded typing
#
# Every keystroke this daemon sends to a session happens inside `typing_scope`, which writes the intent to the
# effects ledger first and the result after. The scope belongs to the thread that opened it, so the daemon's
# threads (inbound workers, the watchdog) never share one.

_scope = threading.local()


@contextlib.contextmanager
def typing_scope(paths: comms_lib.Paths, ws_ref: str, surface_ref: str, source: str, *, kind: str, ref: str,
                 anchor: float | None = None, slack_ts: str = "", batch=()):
    """Record the intent to type into `ws_ref`, yield the keys to type with, and record how it ended. Raises
    `session_effects.Refused`, before anything is typed, when it can't be recorded or isn't allowed. `batch` is a
    list of {ref, anchor, slack_ts} for older messages typed in the same turn: each has its own intent, all begun
    before anything is typed, and each gets the same result. A refusal says which message it was for."""
    begun: list[str] = []

    def begin(**given):
        try:
            begun.append(session_effects.begin(ws_ref, source, kind=kind, component="comms",
                                               once_tap=given.get("ref", "") if kind == "tap" else "", **given))
        except session_effects.Refused as refusal:
            refusal.slack_ts = given.get("slack_ts", "")
            for effect_id in begun:  # nothing is typed, so the ones already begun say so
                session_effects.finish(effect_id, "failed", error="not recorded")
            raise

    def transport(method, params):
        """An exit status of 0 is an answer whatever the body; a timeout raises, because the keystroke may have
        landed and is then recorded as unknown, not failed (a typing begun in the default mode reads it as a refusal,
        as it always did)."""
        comms_lib.clear_last_run()
        answer = _cmux_rpc(paths, method, params)
        if answer is not None:
            return answer
        ran = comms_lib.last_run()  # how the command just run ended, if one was run
        if ran and ran[1].startswith("timeout"):
            raise TimeoutError(method)
        return {} if ran and ran[0] == 0 else None

    # Asked once, here, when the typing begins: the default mode types as it always did, recording nothing, and a
    # typing begun in Pro mode keeps Pro mode's rules to its end.
    if not session_effects.active():
        keys = session_gate.Keys(transport, surface_ref)
        outer = getattr(_scope, "keys", None)
        _scope.keys = keys
        try:
            yield keys
        finally:
            _scope.keys = outer
        return

    for older in batch:
        begin(**older)
    begin(ref=ref, anchor=anchor, slack_ts=slack_ts)
    effect_id, others = begun[-1], begun[:-1]
    try:
        keys = session_effects.Keys(effect_id, transport, surface_ref, ws_ref, also=others)
    except session_effects.Refused:
        for each in begun:
            session_effects.finish(each, "failed", error="not recorded")
        raise
    outer = getattr(_scope, "keys", None)
    _scope.keys = keys
    try:
        yield keys
    except BaseException:
        keys.raised = keys.raised or keys.sent > 0  # an error nobody expected after it started: the text may be there
        raise
    finally:
        _scope.keys = outer
        keys.finish()


def _active_keys(surface_ref: str, paths: comms_lib.Paths | None = None):
    keys = getattr(_scope, "keys", None)
    if keys is not None and hasattr(keys, "effect_id"):  # a typing begun in Pro mode: only its own terminal
        if keys.surface_id != surface_ref:
            raise session_effects.Refused("invalid", session_effects.INVALID)
        return keys
    if keys is not None and keys.surface_id == surface_ref:  # a typing begun in the default mode
        return keys
    if paths is not None and not session_effects.active():
        # The default mode types as it always did, with or without a scope: nothing is checked or recorded.
        def transport(method, params):
            return _cmux_rpc(paths, method, params)

        return session_gate.Keys(transport, surface_ref)
    raise session_effects.Refused("invalid", session_effects.INVALID)


def send_enter(paths: comms_lib.Paths, surface_ref: str) -> None:
    """Submit whatever is in the prompt box by writing a carriage return to the
    terminal. `surface.send_key enter` reports success on a warm workspace that
    was never shown on screen, yet the prompt stays unsent (reproduced
    2026-09-28 on a --focus false workspace); a "\\r" through send_text submits
    it at once."""
    _active_keys(surface_ref, paths).carriage_return()


def message_in_box(paths: comms_lib.Paths, surface_ref: str, marker: str, agent: str | None = None) -> bool:
    """Whether this message's own marker is sitting in the session's prompt box: typed, not submitted."""
    return box_has_marker(input_box_text(_surface_read_text(paths, surface_ref, lines=60), agent), marker)


def submit(paths: comms_lib.Paths, surface_ref: str, text: str, marker: str,
           confirmed, agent: str | None = None, retype: bool = True) -> bool:
    """Type text into the warm session and press Enter until `confirmed()` sees
    it in the transcript (see submit_until_confirmed). The trailing newline is
    stripped: send_text streams keystrokes, so a trailing \\n would submit
    mid-paste."""
    delivered = submit_until_confirmed(
        send_text=lambda: _active_keys(surface_ref, paths).text(text.rstrip("\n")),
        enter_only=not retype,  # a message already typed is never typed again; only its Enter is pressed
        press_enter=lambda: send_enter(paths, surface_ref),
        read_box=lambda: input_box_text(_surface_read_text(paths, surface_ref, lines=60), agent),
        confirmed=confirmed,
        marker=marker,
        busy=(lambda: agent_session.shows_copilot_working(
            _surface_read_text(paths, surface_ref, lines=60)))
        if agent == agent_session.COPILOT else (lambda: False),
    )
    keys = getattr(_scope, "keys", None)
    if keys is not None:
        keys.confirmed = delivered  # the transcript is the proof
    return delivered


def deliver_boot(paths: comms_lib.Paths, surface_ref: str, cwd: str, boot_prompt: Path,
                 agent: str, submit_fn=None) -> str | None:
    """Type the boot prompt and return the transcript that recorded it, or None
    if it was never submitted. The session is bound to that exact file — never
    to whichever transcript happens to be newest, which on 2026-09-27/28 was
    often another session's. `submit_fn` defaults to submit."""
    submit_fn = submit_fn or submit
    nonce = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}"
    marker = f"[boot {nonce}]"
    project_dir = project_dir_for_cwd(cwd, agent)
    since = time.time() - 1
    found: list[str] = []

    def confirmed() -> bool:
        hit = find_submission(project_dir, marker, since, agent=agent, cwd=cwd)
        if hit:
            found.append(hit)
        return hit is not None

    if not submit_fn(paths, surface_ref, boot_instruction(boot_prompt, nonce), marker, confirmed,
                     agent=agent):
        return None
    return found[-1]


def _boot_recorded(paths: comms_lib.Paths, ws_ref: str, surface_ref: str, cwd: str, boot_prompt: Path, agent: str,
                   log) -> str | None:
    """deliver_boot, with the typing recorded. None when the boot prompt was never submitted or was refused."""
    try:
        with typing_scope(paths, ws_ref, surface_ref, "boot", kind="standing", ref="slack-comms"):
            return deliver_boot(paths, surface_ref, cwd, boot_prompt, agent)
    except session_effects.Refused as refusal:
        log(f"boot prompt not typed into {ws_ref}: {refusal}")
        return None


def clear_session(paths: comms_lib.Paths, sess: dict, boot_prompt: Path,
                  agent: str = agent_session.CLAUDE,
                  log=lambda m: None) -> dict:
    """Clear-AND-resume: reset the context window losslessly, then return the
    refreshed session record. Per-message thread continuity comes from
    conversation.jsonl (the boot prompt tells the session to reconstruct it), so
    a reset loses nothing.

    claude — in-place /clear + resume: send /clear (as text, then a separate
    carriage return; a trailing newline inside the same send_text does NOT
    reliably submit a slash command), POLL the bottom of the screen for the
    post-clear welcome and an empty prompt box (feeding during the ~2s reset
    window gets keystrokes swallowed; a full-history read could match the old
    banner), re-deliver the boot prompt, then bind the registry to the
    transcript that recorded it. The workspace and surface are unchanged. If
    the boot prompt never lands, fall back to a lossless respawn.

    droid — respawn: Droid has no /clear slash command with the same semantics,
    so the lossless equivalent is to close this warm workspace and spawn a fresh
    one (a brand-new ws/surface/transcript). close_own_workspace is title-guarded
    to the warm-session title, so it never touches user work."""
    if agent in _RESPAWN_TO_CLEAR:
        close_own_workspace(paths, sess["ws_ref"], log=log)
        clear_session_registry(paths)
        return spawn_session(paths, boot_prompt, log=log, agent=agent) or sess

    surface_ref = sess["surface_ref"]
    try:
        with typing_scope(paths, sess["ws_ref"], surface_ref, "clear", kind="standing", ref="slack-comms") as keys:
            keys.text("/clear")
            time.sleep(0.5)
            send_enter(paths, surface_ref)
    except session_effects.Refused as refusal:
        log(f"not clearing {sess['ws_ref']}: {refusal}")
        return sess

    for _ in range(15):
        time.sleep(1)
        screen = _surface_read_text(paths, surface_ref, lines=40)
        welcomed = "Welcome back" in screen or "Tips for getting started" in screen
        if welcomed and input_box_text(screen) == "":
            break

    time.sleep(1)
    transcript = _boot_recorded(paths, sess["ws_ref"], surface_ref, sess["cwd"], boot_prompt, agent, log)
    if not transcript:
        log(f"boot prompt after /clear never submitted in {sess['ws_ref']} — respawning")
        close_own_workspace(paths, sess["ws_ref"], log=log)
        clear_session_registry(paths)
        return spawn_session(paths, boot_prompt, log=log, agent=agent) or sess
    write_session(paths, sess["ws_ref"], surface_ref, sess["cwd"], transcript, agent=agent)
    return read_session(paths) or sess


def spawned_ledger_path(paths: comms_lib.Paths) -> Path:
    """Per-INSTANCE record of every warm workspace THIS comms instance spawned.
    Lives under comms_dir (derived from COMMS_HOME), so two instances with
    distinct COMMS_HOMEs never see each other's refs — the reconcile scope is the
    instance, not the machine."""
    return paths.comms_dir / "spawned-workspaces.json"


def read_spawned_refs(paths: comms_lib.Paths) -> list[str]:
    """The warm workspace refs this instance has spawned (may include dead ones —
    reconcile prunes them). Empty on missing / malformed ledger."""
    p = spawned_ledger_path(paths)
    try:
        refs = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return [r for r in refs if isinstance(r, str)] if isinstance(refs, list) else []


def record_spawned_ref(paths: comms_lib.Paths, ws_ref: str) -> None:
    """Append `ws_ref` to this instance's spawned-workspaces ledger (idempotent,
    order-preserving). Written atomically so a crash mid-write can't corrupt it."""
    refs = read_spawned_refs(paths)
    if ws_ref in refs:
        return
    refs.append(ws_ref)
    paths.comms_dir.mkdir(parents=True, exist_ok=True)
    p = spawned_ledger_path(paths)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(refs))
    os.replace(tmp, p)


def refs_to_reconcile(spawned: list[str], keep: str | None) -> list[str]:
    """Pure policy: which of THIS instance's spawned refs to close on reconcile —
    every spawned ref except `keep`, de-duplicated in first-seen order. Scoping to
    the instance's OWN ledger (not a machine-wide title scan) is the fix for a
    second comms instance / a live validation run closing the production session."""
    seen: set[str] = set()
    out: list[str] = []
    for ws in spawned:
        if ws == keep or ws in seen:
            continue
        seen.add(ws)
        out.append(ws)
    return out


def parse_ws_ref_from_output(out: str, err: str) -> str | None:
    """Extract the first ``workspace:\\d+`` ref from combined stdout+stderr.
    Used after a failed/timed-out new-workspace call: cmux may have assigned a
    ref and printed it before the timeout fired, leaving an untracked orphan."""
    m = re.search(r"workspace:\d+", out + err)
    return m.group(0) if m else None


def untracked_warm_refs(warm_refs: list[str], spawned_refs: list[str],
                        keep: str | None) -> list[str]:
    """This instance's warm workspaces (from list_warm_workspaces' instance-tagged
    scan) that are NOT in its spawned ledger and are NOT the kept survivor.  These
    are orphans that slipped through record_spawned_ref — e.g. a timed-out
    new-workspace that created a workspace before the daemon got rc=1."""
    known = set(spawned_refs)
    return [ws for ws in warm_refs if ws != keep and ws not in known]


def list_warm_workspaces(paths: comms_lib.Paths) -> list[str]:
    """Workspace refs whose title is THIS instance's warm-session title.

    Filters on the instance-tagged warm_workspace_title, not the bare
    SESSION_TITLE, so the every-window workspace listing is narrowed to
    this instance's own warm workspaces. That keeps reconcile's orphan-sweep
    pass from ever returning a second comms instance's healthy session."""
    out = list_workspaces_all_windows(paths)
    if out is None:
        return []
    title = warm_workspace_title(paths)
    refs = []
    for line in out.splitlines():
        if title in line:
            m = re.search(r"workspace:\d+", line)
            if m:
                refs.append(m.group(0))
    return refs


def reconcile_warm_workspaces(paths: comms_lib.Paths, keep: str | None, log=lambda m: None) -> None:  # pragma: no cover - live cmux I/O
    """Close every warm workspace THIS instance spawned except `keep`, plus any
    untracked orphan found by a machine-wide title scan.

    Two-pass cleanup:
    1. Ledger pass — close every ref in spawned-workspaces.json that isn't keep.
       Instance-scoped: a second comms instance (distinct COMMS_HOME) cannot
       accidentally close the production session this way.
    2. Title-scan pass — close any of THIS instance's warm workspaces (matched by
       the instance-tagged warm_workspace_title, via list_warm_workspaces) NOT in
       the spawned ledger and NOT keep.  Catches orphans from timed-out spawns
       that created a workspace before record_spawned_ref was reached.  The
       instance tag keeps this from ever reaching a second comms instance's
       healthy warm session; close_own_workspace is title-guarded on top.

    `keep` is rewritten as the sole entry in the spawned ledger afterward."""
    spawned = read_spawned_refs(paths)
    for ws in refs_to_reconcile(spawned, keep):
        close_own_workspace(paths, ws, log=log)
    for ws in untracked_warm_refs(list_warm_workspaces(paths), spawned, keep):
        log(f"closing untracked orphan {ws} (not in spawned ledger)")
        close_own_workspace(paths, ws, log=log)
    # Rewrite the ledger to just the kept ref (the survivor); closed refs are gone.
    paths.comms_dir.mkdir(parents=True, exist_ok=True)
    p = spawned_ledger_path(paths)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps([keep] if keep else []))
    os.replace(tmp, p)


def _warm_launch(agent: str, resolved: tuple[str, str, bool] | None = None) -> str:
    """The cmux `--command` string for a warm `agent` session.

    claude: the explicit binary + flags (NOT the bare `claude` alias, which is
    Opus). The full path means the login shell's alias doesn't apply — so this
    command must declare its OWN backend rather than assume one. Unless the
    model is an explicit COMMS_MODEL pin (see _resolve_warm_model_and_backend),
    it prefixes CLAUDE_CODE_USE_BEDROCK=<0|1> from the SAME model_tiers
    resolution that picked the model id, so the two can never disagree.

    Deliberately NOT prefixed: AWS_REGION / AWS_BEARER_TOKEN_BEDROCK. Those are
    secrets — baking them into a `--command` string would put them in the
    cmux process's argv, visible to any other local user via `ps`, which the
    global credential-handling rule forbids regardless of how convenient it
    would be. They still reach the child correctly: the pane `--command` types
    into is itself a fresh login shell (cmux spawns one per workspace) that
    already sourced ~/.zprofile — the SAME mechanism that makes the AWS vars
    (and the `claude` alias, and every --add-dir root) available to a spawn
    that invokes the alias directly. Only the ONE non-secret routing flag,
    CLAUDE_CODE_USE_BEDROCK, is worth declaring explicitly here, because it is
    the one value this command's own id-shape choice can silently disagree
    with if left to ambient inheritance (2026-09-05 review finding) — the AWS
    vars have no such shape-matching hazard, only a delivery mechanism, and
    that mechanism already works.

    Quote the model slug — the [1m] brackets are shell glob chars. Scope to
    its OWN surface: ~/dev/assistant (its code + boot prompt — so it can
    evolve its own behavior) + ~/.assistant (runtime state: conversation.jsonl,
    session.json) + ~/.architect (reads Assistant's proposals/ledger) + /tmp.
    Deliberately NOT ~/.claude (global CLAUDE.md + settings.json — a session
    must not widen its own rules/permissions) and NOT all of ~/dev.
    Lesson-writing still works via a subprocess (assistant-curator.py) gated
    by an explicit human `y`. A custom claude_alias() starts with these flags
    plus whatever folders and flags the alias itself adds.

    copilot: the same --add-dir roots, but --allow-all lets it reach any
    folder, so the roots don't fence it the way they fence Claude.

    droid: the single-source launch_command(DROID) — settings + --auto high +
    optional --append-system-prompt-file. Droid scopes via --cwd + its settings,
    so we invent NO --add-dir here; the caller passes --cwd."""
    add_dirs = (REPO_ROOT, HOME / ".assistant", HOME / ".architect", "/tmp")
    if agent == agent_session.DROID:
        return agent_session.session_command(agent, home=HOME)
    if agent == agent_session.COPILOT:
        return agent_session.session_command(
            agent, home=HOME, model=agent_session.copilot_model("comms"),
            add_dirs=add_dirs)
    model, backend, pinned = resolved or _resolve_warm_model_and_backend()
    prefix = "" if pinned else f"CLAUDE_CODE_USE_BEDROCK={'1' if backend == 'bedrock' else '0'} "
    return agent_session.session_command(
        agent, home=HOME, model=model, add_dirs=add_dirs, env_prefix=prefix)


def await_ready(read_screen, ready_re, trust_marker, answer_trust,
                attempts, sleep=time.sleep):
    """Poll the boot screen until the ready marker appears, auto-answering the
    first-launch trust prompt the moment it is seen.

    Pure control flow (all I/O is injected) so the readiness/trust ordering is
    unit-testable without a live cmux. Returns ``(ready, trust_answered)``.

    The trust-answer is folded INTO the poll rather than fired once before it:
    a slow cold boot can render the prompt after any fixed pre-loop wait, and a
    missed answer stalls the session forever — the 2026-08-21 comms outage.
    ``answer_trust`` fires at most once (Claude re-renders the same prompt on
    every frame until it is answered; sending "1"+Enter repeatedly would leak
    keystrokes into the REPL once accepted). ``trust_marker`` is None for agents
    with no known auto-answerable gate (droid), so the branch never misfires.
    Readiness is checked before trust each iteration so an already-ready screen
    short-circuits without touching the surface."""
    trust_answered = False
    for _ in range(attempts):
        screen = read_screen()
        if ready_re.search(screen):
            return True, trust_answered
        if trust_marker and not trust_answered and trust_marker in screen:
            answer_trust()
            trust_answered = True
        sleep(1)
    return False, trust_answered


def _abandon_failed_spawn(paths: comms_lib.Paths, ws_ref: str | None,
                          log=lambda m: None) -> None:  # pragma: no cover - live cmux I/O
    """Close the single workspace a failed spawn just created.

    Every spawn_session failure path AFTER new-workspace made a workspace used to
    return None without closing it. When claude never reached the ready marker (a
    bad boot, a slow machine), the watchdog respawned every tick and each attempt
    leaked one live workspace — ~200 piled up on 2026-09-14 and killed cmux.

    Closes ONLY ws_ref, via title-guarded close_own_workspace — never a
    machine-wide title scan. A machine-wide scan (reconcile with keep=None) would
    also close a SECOND comms instance's healthy warm session (same SESSION_TITLE,
    different COMMS_HOME), so a failing instance would kill a healthy one on every
    tick. Targeting one ref keeps cleanup instance-safe. ws_ref is None only on
    the no-ref path (cmux returned success but printed no ref); there is nothing
    to target there, so warn and let the next successful spawn's reconcile sweep
    the orphan via its title-scan pass."""
    if not ws_ref:
        log("failed spawn produced no workspace ref — cannot target-close; "
            "next successful reconcile will sweep any orphan")
        return
    try:
        close_own_workspace(paths, ws_ref, log=log)
    except Exception as e:  # noqa: BLE001 — cleanup is best-effort; never mask the spawn failure
        log(f"cleanup after failed spawn errored: {e}")


def spawn_session(paths: comms_lib.Paths, boot_prompt: Path, log=lambda m: None,
                  agent: str | None = None) -> dict | None:
    """Spawn a fresh warm cmux session and deliver the responder boot prompt.
    Returns the session record on success, None on failure. Mirrors pulse.py's
    proven dispatch sequence.

    Provider comes from agent_session.warm_agent() (env → comms pin → llm.provider
    → claude) unless the caller pins `agent`. The launch, readiness gate, and
    trust-prompt auto-answer are all resolved per-agent through agent_session so
    Claude's behavior is byte-identical to before while Droid gets its own."""
    agent = agent or picked_warm_agent()
    cmux = str(paths.cmux_bin)
    rc, _, err = comms_lib.run_cmd([cmux, "ping"], timeout=10)
    if rc != 0:
        log(f"cmux isn't answering ({err.strip()[:120]}) — cannot spawn warm session")
        return None

    cwd = str(DISPATCH_CWD)
    # Resolve the model/backend ONCE and use it for BOTH the launch flag and the
    # recorded id, so a `claude-backend` toggle mid-boot can't make the record
    # disagree with what the session actually launched with (claude only; droid
    # has no such id).
    resolved = _resolve_warm_model_and_backend() if agent == agent_session.CLAUDE else None
    launch = _warm_launch(agent, resolved=resolved)
    rc, out, err = comms_lib.run_cmd(
        [cmux, "new-workspace", "--cwd", cwd, "--name", warm_workspace_title(paths),
         "--focus", "false", "--command", launch], timeout=30)
    if rc != 0:
        log(f"new-workspace failed rc={rc}: {err.strip()[:200]}")
        # cmux may have assigned a workspace ref before timing out — record it
        # immediately so the next reconcile (on the following successful spawn)
        # closes it rather than leaving it as a permanent orphan.
        # cmux may have assigned a workspace ref before timing out. Record it (so
        # a later reconcile still catches it if the close below fails), then close
        # it now — under a persistent new-workspace timeout no successful spawn
        # ever comes to run reconcile, so waiting for "next reconcile" leaks.
        partial = parse_ws_ref_from_output(out, err)
        if partial:
            record_spawned_ref(paths, partial)
            log(f"recorded partial spawn {partial}")
            _abandon_failed_spawn(paths, partial, log=log)
        return None
    m = re.search(r"workspace:\d+", out)
    if not m:
        log(f"no workspace ref in: {out.strip()[:200]}")
        _abandon_failed_spawn(paths, None, log=log)
        return None
    ws_ref = m.group(0)
    # Record the ref BEFORE the surface lookup: if any later step early-returns,
    # this instance's next reconcile still knows to clean up the workspace it made.
    record_spawned_ref(paths, ws_ref)

    rc, out, _ = comms_lib.run_cmd([cmux, "list-pane-surfaces", "--workspace", ws_ref], timeout=15)
    sm = re.search(r"surface:\d+", out)
    if not sm:
        log(f"no surface for {ws_ref}")
        _abandon_failed_spawn(paths, ws_ref, log=log)
        return None
    surface_ref = sm.group(0)

    # Readiness gate: poll the boot screen for the per-agent ready marker
    # (banner or status bar), answering the first-launch trust prompt if/when it
    # shows. Both are delegated to await_ready so the ordering is unit-tested.
    def _answer_trust() -> None:
        try:
            with typing_scope(paths, ws_ref, surface_ref, "trust", kind="standing", ref="slack-comms") as keys:
                keys.text(agent_session.trust_answer(agent))
                # send_text streams keystrokes; give "1" a beat to land before Enter so
                # the selection isn't submitted empty (mirrors submit()'s pattern).
                time.sleep(0.5)
                send_enter(paths, surface_ref)
        except session_effects.Refused as refusal:
            log(f"trust answer not typed into {ws_ref}: {refusal}")  # the session is then never ready, and is closed

    ready, trust_answered = await_ready(
        read_screen=lambda: _surface_read_text(paths, surface_ref),
        ready_re=agent_session.ready_re(agent),
        trust_marker=agent_session.trust_marker(agent),
        answer_trust=_answer_trust,
        attempts=READY_ATTEMPTS,
    )
    if not ready:
        # "answer sent" — not "accepted": if the RPC dropped or the keystroke
        # raced acceptance, the prompt can still be up. Distinct from the
        # no-trust-seen case so the next outage triage isn't misled.
        detail = " (trust prompt seen; answer sent)" if trust_answered else ""
        log(f"{agent} never ready in {ws_ref}/{surface_ref}{detail}")
        _abandon_failed_spawn(paths, ws_ref, log=log)
        return None

    input_ready_re = _INPUT_READY_RE.get(agent)
    if input_ready_re:
        await_ready(
            read_screen=lambda: _surface_read_text(paths, surface_ref, lines=40),
            ready_re=input_ready_re, trust_marker=None, answer_trust=lambda: None,
            attempts=INPUT_READY_SEC,
        )

    # Deliver the responder boot prompt by reference, and keep the session only
    # if its transcript shows the prompt was submitted.
    transcript = _boot_recorded(paths, ws_ref, surface_ref, cwd, boot_prompt, agent, log)
    if not transcript:
        log(f"{agent} boot prompt never submitted in {ws_ref}/{surface_ref}")
        _abandon_failed_spawn(paths, ws_ref, log=log)
        return None

    # Record the EXACT id this session launched with — the same `resolved` tuple
    # _warm_launch used above, captured once so a mid-boot backend toggle can't
    # desync the record from the running session.
    spawn_model = (resolved[0] if resolved else
                   agent_session.copilot_model("comms") if agent == agent_session.COPILOT else None)
    spawn_alias = agent_session.claude_alias() if agent == agent_session.CLAUDE else ""
    write_session(paths, ws_ref, surface_ref, cwd, transcript, agent=agent, model=spawn_model,
                  alias=spawn_alias)
    log(f"warm session ready: {ws_ref} / {surface_ref} (transcript={transcript})")
    reconcile_warm_workspaces(paths, keep=ws_ref, log=log)
    return read_session(paths)
