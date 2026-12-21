#!/usr/bin/env python3
"""rex_backend — Rex answering the commands Assistant sends to cmux.

Assistant keeps its agent sessions in cmux by default, or in Rex when configured
(src/assistant/session_backend.py decides), and then every script that would run
`cmux <command>` runs this file with the same arguments. It answers from Rex in
the shapes cmux uses, so no caller needs a second code path:

    ping                                   tree [--workspace W] [--json]
    list-windows --json                    list-workspaces | workspace list [--json] [--window W]
    list-panes --workspace W               list-pane-surfaces --workspace W [--pane P]
    read-screen --workspace W [--surface S] [--lines N] [--scrollback]
    new-workspace --cwd D --name T --command C
    close-workspace --workspace W          select-workspace --workspace W
    send --workspace W TEXT                send-key --workspace W KEY
    sessions list --json [--all] [--session ID]
    surface resume show --json --surface S --workspace W
    rpc workspace.list | surface.read_text | surface.send_text | surface.send_key  JSON
    identify [--workspace W]               focus-window --window W
    events                                 (agent turn-end and needs-input events, one JSON object a line)

How Rex's objects stand in for cmux's:

    cmux window     is the Rex server      window:1     UUID from server.status instance_id
    cmux workspace  is a Rex session       workspace:N  UUID from session:<uuid>
    cmux pane       is a Rex window/tab    pane:N       UUID from window:<uuid>
    cmux surface    is a Rex block         surface:N    UUID from block:<uuid>

Agent sessions come natively from Rex's `block call program_resume_records` and
`block call program_status`, covering Claude Code, Copilot, and Factory Droid.

This file is run through its `#!` line, which on a Mac without Homebrew's Python
first on PATH is Apple Python 3.9. It uses stdlib only and stays Python 3.9+ safe.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_session  # noqa: E402

TIMEOUT_SEC = 10
EVENTS_POLL_SEC = 2.0

# Where `rex` lives when launchd's PATH is short.
REX_PATHS = (
    "~/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex",
    "/opt/homebrew/bin/rex",
    "/usr/local/bin/rex",
    "~/.local/bin/rex",
)
_CONTEXT_VARS = ("REX_SESSION", "REX_WINDOW", "REX_BLOCK", "REX_CLIENT")
_NAMESPACE = uuid.UUID("7a4e6b21-8c3d-4e92-b1a0-5d9c3e2f4a88")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_FRAC_RE = re.compile(r"\.(\d+)")
# cmux key names mapped to Rex key syntax. Unknown keys are refused instead of
# passed through so a typo never sends unintended input.
_KEYS = {
    "enter": "enter", "return": "enter",
    "escape": "escape", "esc": "escape",
    "tab": "tab", "shift+tab": "shift+tab",
    "backspace": "backspace", "delete": "delete", "space": "space",
    "up": "up", "down": "down", "left": "left", "right": "right",
    "home": "home", "end": "end",
    "pageup": "pageup", "pagedown": "pagedown",
}
_DISPLAY_NAMES = {
    agent_session.CLAUDE: "Claude Code",
    agent_session.COPILOT: "GitHub Copilot",
    agent_session.DROID: "Factory Droid",
}
_VALUE_FLAGS = (
    "--workspace", "--surface", "--window", "--pane", "--lines", "--cwd", "--name", "--command",
    "--focus", "--id-format", "--session", "--category", "--description", "--after", "--cursor-file",
    "--limit",
)
_SEND_FLAGS = ("--workspace", "--surface")
_PLAIN_FLAGS = ("--json", "--all", "--scrollback", "--force", "--reconnect", "--no-heartbeat", "--no-ack")
_CHUNK = 2000
_MAX_WORKERS = 8
_NO_WORKSPACE = ("invalid_params", "Missing or invalid workspace_id")
_NO_SURFACE = ("not_found", "Surface not found for the given surface_id")


class Failure(Exception):
    """A command that can't be answered: printed as cmux prints its own, `Error: <code>: <message>`."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


# ── rex ───────────────────────────────────────────────────────────────────────

def rex_bin() -> str:
    """Rex's CLI path: $ASSISTANT_REX_BIN, $REX_BIN, $REX_BIN_DIR/rex, PATH, then known install locations."""
    for var in ("ASSISTANT_REX_BIN", "REX_BIN"):
        override = (os.environ.get(var) or "").strip()
        if override:
            return override
    bin_dir = (os.environ.get("REX_BIN_DIR") or "").strip()
    if bin_dir:
        candidate = os.path.join(bin_dir, "rex")
        if os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("rex")
    if found:
        return found
    for raw in REX_PATHS:
        candidate = os.path.expanduser(raw)
        if os.access(candidate, os.X_OK):
            return candidate
    return "rex"


def _rex(*args: str, keep_context: bool = False) -> tuple:
    """(exit status, stdout, stderr) of one rex command with autostart disabled."""
    if keep_context:
        env = dict(os.environ)
    else:
        env = {k: v for k, v in os.environ.items() if k not in _CONTEXT_VARS}
    try:
        done = subprocess.run(
            [rex_bin(), "--autostart=false", *args],
            capture_output=True, text=True, timeout=TIMEOUT_SEC, env=env,
        )
    except subprocess.TimeoutExpired:
        raise Failure("timeout", f"rex didn't answer in {TIMEOUT_SEC}s") from None
    except OSError as exc:
        raise Failure("unavailable", f"rex can't be run ({exc})") from None
    return done.returncode, done.stdout, done.stderr


def _must(*args: str, keep_context: bool = False) -> str:
    rc, out, err = _rex(*args, keep_context=keep_context)
    if rc != 0:
        raise Failure("rex_error", err.strip() or f"rex {args[0]} exit {rc}")
    return out


def _json_cmd(*args: str, keep_context: bool = False) -> dict:
    out = _must(*args, keep_context=keep_context)
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Failure("rex_error", f"rex {args[0]} returned invalid JSON")
    return data


def _block_call(session_id: str, block_id: str, method: str) -> dict:
    """Call a Rex terminal block method; return {} when the block doesn't support it or exited."""
    rc, out, _ = _rex("block", "call", "-s", session_id, "-b", block_id, method)
    if rc != 0:
        return {}
    try:
        data = json.loads(out)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _rex_uuid(raw_id: str) -> str:
    tail = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
    if _UUID_RE.match(tail):
        return tail.upper()
    return str(uuid.uuid5(_NAMESPACE, raw_id)).upper()


def _stable_ref(kind: str, rex_id: str) -> str:
    """Deterministic positive 12-digit ref derived from the Rex object's UUID.
    Never shifts when sibling sessions, windows, or blocks are added or closed."""
    num = (uuid.UUID(_rex_uuid(rex_id)).int % 900_000_000_000) + 100_000_000_000
    return f"{kind}:{num}"


def _parallel(fn, items: list) -> list:
    if len(items) <= 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(items))) as pool:
        return list(pool.map(fn, items))


def _parse_iso(value) -> Optional[float]:
    """Parse an RFC 3339 timestamp to UTC epoch seconds, Python 3.9 compatible."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = _FRAC_RE.sub(lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _is_terminal_block(block: dict) -> bool:
    creator = str(block.get("creator_name") or "")
    if creator:
        return creator == "com.superlogical.terminal"
    flavor = str(block.get("flavor") or "")
    if flavor:
        return flavor.startswith("com.superlogical.terminal")
    return True


def _proc_info(proc: dict) -> tuple:
    """Extract (candidate_pids, foreground_pid, cwd) from `rex block call process`."""
    pids = []
    fg_pid = None
    cwd = ""
    fg = proc.get("foreground") if isinstance(proc.get("foreground"), dict) else None
    if fg:
        pid = fg.get("pid")
        if type(pid) is int and pid > 0:
            fg_pid = pid
            pids.append(pid)
        if isinstance(fg.get("cwd"), str) and fg["cwd"]:
            cwd = fg["cwd"]
    ancestors = proc.get("ancestors") if isinstance(proc.get("ancestors"), list) else []
    for anc in ancestors:
        if not isinstance(anc, dict):
            continue
        pid = anc.get("pid")
        if type(pid) is int and pid > 0 and pid not in pids:
            pids.append(pid)
        if not cwd and isinstance(anc.get("cwd"), str) and anc["cwd"]:
            cwd = anc["cwd"]
    child = proc.get("child") if isinstance(proc.get("child"), dict) else None
    if child:
        pid = child.get("pid")
        if type(pid) is int and pid > 0 and pid not in pids:
            pids.append(pid)
    return pids, fg_pid, cwd


def _ps_ttys(pids: list) -> dict:
    """Resolve {pid: tty_name} in one `ps` call for every candidate block pid."""
    unique = sorted(set(pids))
    if not unique:
        return {}
    try:
        done = subprocess.run(
            ["ps", "-o", "pid=,tty=", "-p", ",".join(map(str, unique))],
            capture_output=True, text=True, timeout=TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for line in done.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit():
            tty = fields[1].replace("/dev/", "", 1)
            if tty not in ("?", "??", "-"):
                found[int(fields[0])] = tty
    return found


def _window_blocks(window: dict) -> list:
    """Unique blocks across a Rex window's layers, in order."""
    seen = set()
    out = []
    for layer in window.get("layers") or []:
        if not isinstance(layer, dict):
            continue
        for block in layer.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            bid = block.get("block_id")
            if isinstance(bid, str) and bid and bid not in seen:
                seen.add(bid)
                out.append(block)
    return out


def tree(details: bool = True, workspace=None, strict: bool = True) -> dict:
    """Rex sessions, windows, and blocks as cmux's `tree --all --json` document.
    With `workspace`, resolves from `rex ls --json` first and inspects only that session.
    With `details=False`, skips per-block `process`/`title` calls and `ps` tty resolution."""
    status, listed = _parallel(lambda cmd: _json_cmd(*cmd), [
        ("api", "call", "server.status"),
        ("ls", "--json"),
    ])
    raw_sessions = listed.get("sessions")
    if not isinstance(raw_sessions, list):
        raise Failure("rex_error", "rex ls returned no sessions list")
    entries = []
    for entry in raw_sessions:
        if not isinstance(entry, dict):
            continue
        sid = entry.get("session_id")
        if not isinstance(sid, str) or not sid:
            continue
        ws_index = len(entries)
        stub = {
            "id": _rex_uuid(sid),
            "ref": _stable_ref("workspace", sid),
            "title": str(entry.get("label") or "").strip() or "Terminal",
            "rex_session_id": sid,
        }
        entries.append((ws_index, entry, stub))
    if workspace is not None:
        entries = [item for item in entries if _matches(item[2], workspace, rex_key="rex_session_id", allow_title=True)]
        if not entries:
            if strict:
                raise Failure(*_NO_WORKSPACE)
            return {"windows": []}
    if not entries:
        return {"windows": []}
    details_list = _parallel(lambda item: _json_cmd("session", "inspect", item[1]["session_id"], "--json"), entries)
    inspected_sessions = [(ws_index, entry, detail) for (ws_index, entry, _), detail in zip(entries, details_list)]
    terminal_blocks = []
    block_meta = {}
    for _, entry, detail in inspected_sessions:
        sid = entry["session_id"]
        for win in detail.get("windows") or []:
            if not isinstance(win, dict):
                continue
            for block in _window_blocks(win):
                bid = block["block_id"]
                if _is_terminal_block(block):
                    if details:
                        terminal_blocks.append((sid, bid, block))
                    else:
                        block_meta[(sid, bid)] = ([], None, "", str(block.get("label") or ""), "terminal")
                else:
                    kind = str(block.get("flavor") or block.get("creator_name") or "other")
                    block_meta[(sid, bid)] = ([], None, "", str(block.get("label") or ""), kind)
    all_pids = []
    if terminal_blocks:
        calls = [(sid, bid, method) for sid, bid, _ in terminal_blocks for method in ("process", "title")]
        results = _parallel(lambda c: _block_call(c[0], c[1], c[2]), calls)
        for index, (sid, bid, block) in enumerate(terminal_blocks):
            proc, title_doc = results[index * 2], results[index * 2 + 1]
            pids, fg_pid, cwd = _proc_info(proc)
            all_pids.extend(pids)
            title = str(title_doc.get("title") or block.get("label") or "")
            block_meta[(sid, bid)] = (pids, fg_pid, cwd, title, "terminal")
    ttys = _ps_ttys(all_pids)
    workspaces = []
    for ws_index, entry, detail in inspected_sessions:
        sid = entry["session_id"]
        active_win_id = detail.get("active_window_id")
        raw_windows = [w for w in (detail.get("windows") or []) if isinstance(w, dict) and w.get("window_id")]
        has_active = any(w["window_id"] == active_win_id for w in raw_windows)
        panes = []
        ws_surface_index = 0
        ws_cwd = ""
        for p_index, win in enumerate(raw_windows):
            wid = win["window_id"]
            pane_id = _rex_uuid(wid)
            pane_ref = _stable_ref("pane", wid)
            pane_focused = (wid == active_win_id) if has_active else (p_index == 0)
            focused_bid = win.get("focused_block_id")
            blocks = _window_blocks(win)
            has_focused_block = any(b["block_id"] == focused_bid for b in blocks)
            surfaces = []
            for s_in_pane, block in enumerate(blocks):
                bid = block["block_id"]
                pids, fg_pid, cwd, title, stype = block_meta[(sid, bid)]
                selected_in_pane = (bid == focused_bid) if has_focused_block else (s_in_pane == 0)
                focused = pane_focused and selected_in_pane
                tty = next((ttys[p] for p in pids if p in ttys), "")
                if focused and cwd:
                    ws_cwd = cwd
                elif not ws_cwd and cwd:
                    ws_cwd = cwd
                surfaces.append({
                    "id": _rex_uuid(bid), "ref": _stable_ref("surface", bid),
                    "index": ws_surface_index, "index_in_pane": s_in_pane,
                    "pane_id": pane_id, "pane_ref": pane_ref,
                    "title": title, "tty": tty, "type": stype, "url": None,
                    "selected": selected_in_pane, "selected_in_pane": selected_in_pane,
                    "focused": focused, "active": focused, "here": False,
                    "cwd": cwd, "foreground_pid": fg_pid,
                    "rex_session_id": sid, "rex_window_id": wid, "rex_block_id": bid,
                })
                ws_surface_index += 1
            selected_surface = next((s for s in surfaces if s["selected"]), None)
            panes.append({
                "id": pane_id, "ref": pane_ref, "index": p_index,
                "focused": pane_focused, "active": pane_focused,
                "surface_count": len(surfaces),
                "surface_ids": [s["id"] for s in surfaces],
                "surface_refs": [s["ref"] for s in surfaces],
                "selected_surface_id": selected_surface["id"] if selected_surface else None,
                "selected_surface_ref": selected_surface["ref"] if selected_surface else None,
                "rex_window_id": wid,
                "surfaces": surfaces,
            })
        selected_ws = ws_index == 0
        ws_title = str(detail.get("label") or entry.get("label") or "").strip() or "Terminal"
        workspaces.append({
            "id": _rex_uuid(sid), "ref": _stable_ref("workspace", sid), "index": ws_index,
            "title": ws_title, "selected": selected_ws, "active": selected_ws,
            "pinned": False, "description": None, "current_directory": ws_cwd,
            "rex_session_id": sid, "panes": panes,
        })
    selected = next((ws for ws in workspaces if ws["selected"]), workspaces[0])
    win_id = _rex_uuid(str(status.get("instance_id") or "rex-window:1"))
    return {"windows": [{
        "id": win_id, "ref": "window:1", "index": 0, "title": "Rex",
        "selected_workspace_id": selected["id"],
        "selected_workspace_ref": selected["ref"],
        "workspace_count": len(workspaces),
        "workspaces": workspaces,
    }]}


def _workspaces(doc: dict) -> list:
    return [ws for window in doc["windows"] for ws in window["workspaces"]]


def _surfaces(ws: dict) -> list:
    return [surface for pane in ws["panes"] for surface in pane["surfaces"]]


def _matches(item: dict, target, rex_key: Optional[str] = None, allow_title: bool = False) -> bool:
    target = str(target or "")
    if not target:
        return False
    if target == item["ref"]:
        return True
    if _UUID_RE.match(target) and target.upper() == item["id"]:
        return True
    if rex_key and target == item.get(rex_key):
        return True
    return allow_title and target == item.get("title")


def find_workspace(doc: dict, target) -> dict:
    for ws in _workspaces(doc):
        if _matches(ws, target, rex_key="rex_session_id", allow_title=True):
            return ws
    raise Failure(*_NO_WORKSPACE)


def find_surface(doc: dict, target, workspace=None) -> tuple:
    """(workspace, surface) for a surface ref, UUID, or Rex block id; with no `target`,
    the workspace's focused surface. Naming neither is refused: typing must never guess a block."""
    if not target and not workspace:
        raise Failure(*_NO_SURFACE)
    scope = [find_workspace(doc, workspace)] if workspace else _workspaces(doc)
    for ws in scope:
        surfaces = _surfaces(ws)
        if target:
            for surface in surfaces:
                if _matches(surface, target, rex_key="rex_block_id"):
                    return ws, surface
        else:
            focused = next((s for s in surfaces if s["focused"]), None)
            if focused is not None:
                return ws, focused
    raise Failure(*_NO_SURFACE)


# ── reading and typing ────────────────────────────────────────────────────────

def read_text(surface: dict, lines=None, scrollback: bool = False) -> str:
    """The block's screen (and scrollback) as text, trimmed of trailing blank rows."""
    del scrollback  # Rex `capture` always includes scrollback
    try:
        count = int(lines) if lines not in (None, "", False) else 0
    except (TypeError, ValueError):
        raise Failure("invalid_params", "lines must be a number") from None
    text = _must("capture", "-s", surface["rex_session_id"], "-b", surface["rex_block_id"], "--trim").rstrip("\n")
    return "\n".join(text.splitlines()[-count:]) if count > 0 else text


def send_text(surface: dict, text: str) -> None:
    for start in range(0, len(text), _CHUNK):
        _must("send", "-s", surface["rex_session_id"], "-b", surface["rex_block_id"],
              "--", text[start:start + _CHUNK])


def send_key(surface: dict, key: str) -> None:
    name = str(key or "").strip().lower()
    rex_key = _KEYS.get(name)
    if rex_key is None:
        held = re.match(r"^(ctrl|control)[+-]([a-z])$", name)
        if not held:
            raise Failure("invalid_params", f"Unknown key {key!r}")
        rex_key = f"ctrl+{held.group(2)}"
    _must("send-key", "-s", surface["rex_session_id"], "-b", surface["rex_block_id"], rex_key)


def _where(ws: dict, surface: dict) -> dict:
    return {
        "surface_id": surface["id"], "surface_ref": surface["ref"],
        "workspace_id": ws["id"], "workspace_ref": ws["ref"],
    }


# ── workspaces ────────────────────────────────────────────────────────────────

def new_workspace(cwd, title, command) -> str:
    """Create a Rex session in `cwd`, label it via `session.set_label` (immune to Cobra flag
    injection), and run `command` through the user's login interactive shell so aliases expand."""
    cwd = cwd or os.path.expanduser("~")
    if not os.path.isdir(cwd):
        raise Failure("invalid_params", f"cwd is not a folder: {cwd}")
    title = title or "Terminal"
    args = ["new", "--cwd", cwd, "--json"]
    if command:
        shell = (os.environ.get("SHELL") or "").strip() or "/bin/zsh"
        args += ["--", shell, "-lic", command]
    created = _json_cmd(*args)
    session_id = created.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise Failure("rex_error", "rex new returned no session_id")
    try:
        _json_cmd(
            "api", "call", "-s", session_id, "session.set_label",
            json.dumps({"session_id": session_id, "label": title}),
        )
    except Failure:
        _rex("session", "kill", session_id)
        raise
    found = _workspaces(tree(details=False, workspace=session_id, strict=False))
    if not found:
        raise Failure("rex_error", f"created session {session_id} not found in session list")
    return found[0]["ref"]


def select_workspace(ws: dict) -> None:
    """Select the session in the first connected Rex app client and focus its active block."""
    listed = _json_cmd("client", "ls", "--json")
    clients = listed.get("clients") if isinstance(listed.get("clients"), list) else []
    app_client = next(
        (c["client_id"] for c in clients
         if isinstance(c, dict) and c.get("client_id")
         and c.get("connection_state", "connected") == "connected"
         and isinstance(c.get("info"), dict) and c["info"].get("kind") == "app"),
        None,
    )
    if not app_client:
        raise Failure("no_client", f"no Rex app client is connected; open Rex and select session {ws['title']}")
    _must("-C", app_client, "do", "session.select", f"session_id={ws['rex_session_id']}")
    focused = next((s for s in _surfaces(ws) if s["focused"]), None)
    if focused is not None:
        _must("block", "focus", "-s", ws["rex_session_id"], focused["rex_block_id"])


# ── agent sessions ────────────────────────────────────────────────────────────

def _resume_session_id(argv) -> Optional[str]:
    """Extract a coding agent's session id from a resume argv list."""
    if not isinstance(argv, list):
        return None
    for index, raw in enumerate(argv):
        arg = str(raw)
        for prefix in ("--resume=", "--session-id=", "-r="):
            if arg.startswith(prefix):
                value = arg[len(prefix):].strip()
                if value:
                    return value
        if arg in ("--resume", "--session-id", "-r") and index + 1 < len(argv):
            value = str(argv[index + 1]).strip()
            if value and not value.startswith("-"):
                return value
    return None


def _pick_resume_record(records) -> tuple:
    """Pick the active (chosen, else newest) resume record with an extractable session id."""
    if not isinstance(records, list):
        return None, None
    candidates = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        direct = rec.get("session_id") if isinstance(rec.get("session_id"), str) and rec.get("session_id") else None
        sid = (_resume_session_id(rec.get("command"))
               or _resume_session_id(rec.get("reported_command"))
               or direct)
        if sid:
            candidates.append((rec, sid))
    if not candidates:
        return None, None
    return next((pair for pair in candidates if pair[0].get("chosen") is True), candidates[0])


def _pick_status_record(records) -> dict:
    """Pick the root (or first) program_status record for a block."""
    if not isinstance(records, list):
        return {}
    dicts = [r for r in records if isinstance(r, dict)]
    if not dicts:
        return {}
    return next((r for r in dicts if not r.get("id")), dicts[0])


def _session_for_surface(ws: dict, surface: dict) -> Optional[dict]:
    """One cmux `sessions list` row for `surface`, or None when no agent session is recorded."""
    if surface["type"] != "terminal":
        return None
    sid_rex, bid_rex = surface["rex_session_id"], surface["rex_block_id"]
    resume_doc = _block_call(sid_rex, bid_rex, "program_resume_records")
    rec, session_id = _pick_resume_record(resume_doc.get("records"))
    if rec is None:
        return None
    program = str(rec.get("program") or "").strip().lower()
    provider = agent_session.agent_from_kind(program)
    if provider is not None:
        kind = agent_session.CMUX_KIND[provider]
        display = _DISPLAY_NAMES[provider]
        transcript = agent_session.transcript_for_session(provider, session_id)
    elif program:
        kind, display, transcript = program, program, None
    else:
        return None
    status_doc = _block_call(sid_rex, bid_rex, "program_status")
    status_rec = _pick_status_record(status_doc.get("records"))
    rex_state = str(status_rec.get("state") or "idle").lower()
    if rex_state not in ("idle", "working", "done", "blocked", "error"):
        rex_state = "idle"
    if rex_state == "working":
        status, waiting_for = "busy", None
    elif rex_state == "blocked":
        status = "waiting"
        waiting_for = status_rec.get("kind") or status_rec.get("msg") or "input needed"
    else:
        status, waiting_for = "idle", None
    owner = rec.get("owner") if isinstance(rec.get("owner"), dict) else {}
    owner_pid = owner.get("pid")
    pid = owner_pid if type(owner_pid) is int and owner_pid > 0 else surface.get("foreground_pid")
    cwd = rec.get("cwd") or surface.get("cwd") or None
    if pid is None or cwd is None:
        _, fg_pid, proc_cwd = _proc_info(_block_call(sid_rex, bid_rex, "process"))
        if pid is None:
            pid = fg_pid
        if cwd is None and proc_cwd:
            cwd = proc_cwd
    started = _parse_iso(rec.get("reported_at"))
    status_updated = _parse_iso(status_rec.get("updated_at"))
    try:
        on_disk = os.stat(transcript) if transcript else None
    except OSError:
        on_disk = None
    written = on_disk.st_mtime if on_disk else None
    times = [t for t in (started, status_updated, written) if t is not None]
    updated = max(times) if times else None
    cmd = rec.get("command")
    launch_args = [str(item) for item in cmd] if isinstance(cmd, list) else []
    return {
        "session_id": session_id, "agent": kind, "agent_display_name": display,
        "agent_lifecycle": "running",
        "workspace_id": ws["id"], "workspace_ref": ws["ref"],
        "surface_id": surface["id"], "surface_ref": surface["ref"],
        "cwd": cwd, "launch_working_directory": cwd, "pid": pid,
        "transcript_path": transcript,
        "started_at": _iso(started) if started else None,
        "updated_at": _iso(updated) if updated else None,
        "updated_at_unix": updated,
        "active_for_surface": True, "active_for_workspace": True, "is_restorable": False,
        "status": status, "waiting_for": waiting_for,
        "rex_state": rex_state, "status_updated_at": status_updated,
        "transcript_size": on_disk.st_size if on_disk else 0,
        "launch_arguments": launch_args,
    }


def sessions(doc: dict) -> list:
    """Live agent sessions across all Rex terminal blocks, as cmux `sessions list` rows."""
    pairs = [(ws, surface) for ws in _workspaces(doc) for surface in _surfaces(ws) if surface["type"] == "terminal"]
    return [row for row in _parallel(lambda pair: _session_for_surface(pair[0], pair[1]), pairs) if row is not None]


def _workspace_events(write, sleep=time.sleep, rounds=None) -> None:
    """Emit cmux workspace lifecycle events (`workspace.created|renamed|selected|closed`) from Rex."""
    seen = None
    seen_selected = None
    count = 0
    while rounds is None or count < rounds:
        count += 1
        try:
            live = _workspaces(tree(details=False))
        except Failure:
            live = None
        if live is not None:
            now = {ws["id"]: (ws["ref"], ws["title"]) for ws in live}
            now_selected = next((ws["id"] for ws in live if ws["selected"]), None)
            if seen is not None:
                for wid, (ref, title) in now.items():
                    if wid not in seen:
                        write(json.dumps({
                            "type": "event", "name": "workspace.created", "category": "workspace",
                            "workspace_id": wid,
                            "payload": {"workspace_id": wid, "workspace_ref": ref, "title": title},
                        }) + "\n")
                    elif seen[wid][1] != title:
                        write(json.dumps({
                            "type": "event", "name": "workspace.renamed", "category": "workspace",
                            "workspace_id": wid,
                            "payload": {"workspace_id": wid, "workspace_ref": ref, "title": title},
                        }) + "\n")
                for wid, (ref, title) in seen.items():
                    if wid not in now:
                        write(json.dumps({
                            "type": "event", "name": "workspace.closed", "category": "workspace",
                            "workspace_id": wid,
                            "payload": {"workspace_id": wid, "workspace_ref": ref, "title": title},
                        }) + "\n")
                if now_selected is not None and now_selected != seen_selected and now_selected in now:
                    ref, title = now[now_selected]
                    write(json.dumps({
                        "type": "event", "name": "workspace.selected", "category": "workspace",
                        "workspace_id": now_selected,
                        "payload": {"workspace_id": now_selected, "workspace_ref": ref, "title": title},
                    }) + "\n")
            seen, seen_selected = now, now_selected
        if rounds is None or count < rounds:
            sleep(EVENTS_POLL_SEC)


def events(write, sleep=time.sleep, rounds=None, category="agent") -> None:
    """Emit cmux-compatible agent or workspace events from Rex, one JSON line each."""
    if category == "workspace":
        _workspace_events(write, sleep=sleep, rounds=rounds)
        return
    seen = {}
    count = 0
    while rounds is None or count < rounds:
        count += 1
        try:
            live = sessions(tree(details=False)) if category == "agent" else None
        except Failure:
            live = None
        now = {}
        for row in live or []:
            key = (row["surface_id"], row["session_id"])
            state = row["rex_state"]
            now[key] = (state, row["status_updated_at"], row["transcript_size"])
            if key not in seen:
                continue
            was_state, was_updated, was_size = seen[key]
            name = None
            if state == "blocked":
                if was_state != "blocked":
                    name = ("agent.hook.AskUserQuestion"
                            if row.get("waiting_for") == "question"
                            else "agent.hook.Notification")
            elif state in ("done", "idle") and (
                    was_state == "working"
                    or (state == "done" and row["status_updated_at"] != was_updated)
                    or row["transcript_size"] > was_size):
                name = "agent.hook.Stop"
            if name:
                write(json.dumps({
                    "type": "event", "name": name, "category": "agent",
                    "workspace_id": row["workspace_id"],
                    "payload": {
                        "session_id": row["session_id"], "cwd": row["cwd"],
                        "workspace_id": row["workspace_id"], "surface_id": row["surface_id"],
                        "_opencode_request_id": f"rex-{uuid.uuid4()}",
                    },
                }) + "\n")
        if live is not None:
            seen = now
        if rounds is None or count < rounds:
            sleep(EVENTS_POLL_SEC)


def _context(doc: dict, ws: dict, surface: Optional[dict]) -> dict:
    window = next(w for w in doc["windows"] if ws in w["workspaces"])
    return {
        "window_id": window["id"], "window_ref": window["ref"],
        "workspace_id": ws["id"], "workspace_ref": ws["ref"],
        "pane_id": surface["pane_id"] if surface else None,
        "pane_ref": surface["pane_ref"] if surface else None,
        "surface_id": surface["id"] if surface else None,
        "surface_ref": surface["ref"] if surface else None,
        "surface_type": surface["type"] if surface else None,
        "is_browser_surface": False,
    }


def identify(doc: dict, workspace=None) -> dict:
    """cmux `identify`: caller is the block reported by `rex whoami --json`, or `workspace`'s focused block."""
    if workspace:
        ws = next(
            (w for w in _workspaces(doc) if _matches(w, workspace, rex_key="rex_session_id", allow_title=True)),
            None,
        )
        if ws is None:
            raise Failure("not_found", f"Workspace ref not found: {workspace}")
        focused = next((s for s in _surfaces(ws) if s["focused"]), None)
        return {"caller": _context(doc, ws, focused)}
    who = _json_cmd("whoami", "--json", keep_context=True)
    block_id = who.get("block_id")
    session_id = who.get("session_id")
    if block_id:
        for ws in _workspaces(doc):
            for surface in _surfaces(ws):
                if surface["rex_block_id"] == block_id:
                    return {"caller": _context(doc, ws, surface)}
    if session_id:
        for ws in _workspaces(doc):
            if ws["rex_session_id"] == session_id:
                focused = next((s for s in _surfaces(ws) if s["focused"]), None)
                return {"caller": _context(doc, ws, focused)}
    return {"caller": None}


# ── the command line ──────────────────────────────────────────────────────────

def _parse(argv: list) -> tuple:
    """(positional words, {flag: value}) of a cmux command line.
    For `send`, only `--workspace` and `--surface` before the payload are parsed as flags, so
    payloads like `--json`, `--all`, `--force`, or `--` are sent verbatim."""
    words, flags, index = [], {}, 0
    while index < len(argv):
        arg = argv[index]
        is_send = bool(words) and words[0] == "send"
        if is_send:
            if arg == "--" and index + 1 < len(argv):
                words += argv[index + 1:]
                break
            if arg in _SEND_FLAGS and index + 1 < len(argv):
                flags[arg] = argv[index + 1]
                index += 2
                continue
            words += argv[index:]
            break
        if arg == "--":
            words += argv[index + 1:]
            break
        if arg in _VALUE_FLAGS and index + 1 < len(argv):
            flags[arg] = argv[index + 1]
            index += 2
            continue
        if arg in _PLAIN_FLAGS:
            flags[arg] = True
        else:
            words.append(arg)
        index += 1
    return words, flags


def _json(document) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _workspace_list(doc: dict, window=None) -> dict:
    windows = [w for w in doc["windows"] if not window or _matches(w, window)]
    if window and not windows:
        raise Failure("invalid_params", "Missing or invalid window_id")
    first = windows[0] if windows else {}
    return {
        "window_id": first.get("id"), "window_ref": first.get("ref"),
        "workspaces": [{key: ws[key] for key in (
            "id", "ref", "index", "title", "selected", "pinned", "description", "current_directory"
        )} for w in windows for ws in w["workspaces"]],
    }


def _tree_text(doc: dict) -> str:
    lines = []
    for window in doc["windows"]:
        lines.append(f"window {window['ref']} \"{window['title']}\"")
        for ws in window["workspaces"]:
            lines.append(f"├── workspace {ws['ref']} \"{ws['title']}\"" + (" [selected]" if ws["selected"] else ""))
            for pane in ws["panes"]:
                lines.append(f"│   └── pane {pane['ref']}" + (" [focused]" if pane["focused"] else ""))
                for surface in pane["surfaces"]:
                    lines.append(
                        f"│       └── surface {surface['ref']} [{surface['type']}] \"{surface['title']}\" "
                        f"tty={surface['tty']}"
                    )
    return "\n".join(lines) + "\n"


def _rpc(method: str, params: dict) -> dict:
    if method == "workspace.list":
        return _workspace_list(tree(details=True))
    if method not in ("surface.read_text", "surface.send_text", "surface.send_key"):
        raise Failure("method_not_found", "Unknown method")
    ws_target = params.get("workspace_id")
    ws, surface = find_surface(tree(details=False, workspace=ws_target), params.get("surface_id"), ws_target)
    answer = _where(ws, surface)
    if isinstance(params.get("surface_id"), str) and params["surface_id"].startswith("surface:"):
        answer["surface_ref"] = params["surface_id"]
    if method == "surface.read_text":
        text = read_text(surface, params.get("lines"), bool(params.get("scrollback")))
        answer.update(text=text, base64=base64.b64encode(text.encode()).decode())
    elif method == "surface.send_text":
        send_text(surface, str(params.get("text") or ""))
    else:
        send_key(surface, params.get("key"))
    return answer


def run(argv: list, out=None) -> int:
    out = out or sys.stdout
    words, flags = _parse(argv)
    command = words[0] if words else ""
    rest = words[1:]
    as_json = bool(flags.get("--json"))
    workspace = flags.get("--workspace")

    if command in ("--help", "-h", "help"):
        out.write((__doc__ or "").strip() + "\n")
    elif command == "ping":
        _json_cmd("api", "call", "server.status")
        out.write("PONG\n")
    elif command == "tree":
        doc = tree(details=True, workspace=workspace)
        out.write(_json(doc) if as_json else _tree_text(doc))
    elif command == "identify":
        doc = tree(details=False, workspace=workspace, strict=False) if workspace else tree(details=False)
        out.write(_json(identify(doc, workspace)))
    elif command == "focus-window":
        _workspace_list(tree(details=False), flags.get("--window") or "(none)")
        out.write("OK\n")
    elif command == "list-windows":
        out.write(_json([{
            "id": w["id"], "ref": w["ref"], "index": w["index"], "key": w["index"] == 0,
            "selected_workspace_id": w["selected_workspace_id"],
            "workspace_count": w["workspace_count"],
        } for w in tree(details=False)["windows"]]))
    elif command == "list-workspaces" or (command, rest[:1]) == ("workspace", ["list"]):
        listing = _workspace_list(tree(details=as_json), flags.get("--window"))
        out.write(_json(listing) if as_json else "".join(
            f"{'*' if ws['selected'] else ' '} {ws['ref']}  {ws['title']}"
            f"{'  [selected]' if ws['selected'] else ''}\n" for ws in listing["workspaces"]))
    elif command == "list-panes":
        out.write("".join(
            f"{'*' if pane['focused'] else ' '} {pane['ref']}  "
            f"[{pane['surface_count']} {'surface' if pane['surface_count'] == 1 else 'surfaces'}]"
            f"{'  [focused]' if pane['focused'] else ''}\n"
            for pane in find_workspace(tree(details=False, workspace=workspace), workspace)["panes"]))
    elif command == "list-pane-surfaces":
        ws = find_workspace(tree(details=False, workspace=workspace), workspace)
        wanted = flags.get("--pane")
        panes = [pane for pane in ws["panes"] if (_matches(pane, wanted, rex_key="rex_window_id") if wanted else pane["focused"])]
        out.write("".join(
            f"{'*' if surface['selected'] else ' '} {surface['ref']} {surface['id']}  {surface['title']}"
            f"{'  [selected]' if surface['selected'] else ''}\n"
            for pane in panes for surface in pane["surfaces"]))
    elif command == "read-screen":
        _, surface = find_surface(tree(details=False, workspace=workspace), flags.get("--surface"), workspace)
        out.write(read_text(surface, flags.get("--lines"), bool(flags.get("--scrollback"))) + "\n")
    elif command == "new-workspace":
        out.write(f"OK {new_workspace(flags.get('--cwd'), flags.get('--name'), flags.get('--command'))}\n")
    elif command == "close-workspace":
        _must("session", "kill", find_workspace(tree(details=False, workspace=workspace), workspace)["rex_session_id"])
        out.write("OK\n")
    elif command == "select-workspace":
        select_workspace(find_workspace(tree(details=False, workspace=workspace), workspace))
        out.write("OK\n")
    elif command in ("send", "send-key") and rest:
        _, surface = find_surface(tree(details=False, workspace=workspace), flags.get("--surface"), workspace)
        send_text(surface, " ".join(rest)) if command == "send" else send_key(surface, rest[0])
        out.write("OK\n")
    elif (command, rest[:1]) == ("sessions", ["list"]):
        rows = [row for row in sessions(tree(details=False))
                if not flags.get("--session") or row["session_id"] == flags["--session"]]
        out.write(_json({
            "sessions": rows, "total_matches": len(rows), "limit": None,
            "state_dir": None, "stores": [],
        }))
    elif (command, rest[:2]) == ("surface", ["resume", "show"]):
        doc = tree(details=False, workspace=workspace)
        ws, surface = find_surface(doc, flags.get("--surface"), workspace)
        answer = {"surface_ref": surface["ref"], "workspace_ref": ws["ref"], "pane_ref": surface["pane_ref"]}
        row = _session_for_surface(ws, surface)
        if row is not None:
            answer["resume_binding"] = {
                "kind": row["agent"], "name": row["agent_display_name"],
                "checkpoint_id": row["session_id"], "cwd": row["cwd"],
                "source": "rex", "updated_at": row["updated_at_unix"],
            }
        out.write(_json(answer))
    elif command == "rpc" and rest:
        try:
            params = json.loads(rest[1]) if len(rest) > 1 else {}
        except ValueError:
            params = None
        if not isinstance(params, dict):
            raise Failure("invalid_params", "params must be a JSON object")
        out.write(_json(_rpc(rest[0], params)))
    elif command == "events":
        def write(line: str) -> None:
            out.write(line)
            out.flush()
        events(write, category=flags.get("--category", "agent"))
    else:
        sys.stderr.write(f"Error: Unknown command: {command or '(none)'} (sessions are kept in Rex)\n")
        return 2
    return 0


def main(argv=None) -> int:
    try:
        return run(sys.argv[1:] if argv is None else argv)
    except Failure as failure:
        sys.stderr.write(f"Error: {failure}\n")
        return 1
    except (BrokenPipeError, KeyboardInterrupt):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
