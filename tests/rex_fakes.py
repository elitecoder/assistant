#!/usr/bin/env python3
"""A hermetic fake `rex` CLI for tests — zero interaction with any live Rex server.

`FakeRex` points `ASSISTANT_REX_BIN` at this static executable script and passes
per-test JSON state and call-log paths via `ASSISTANT_FAKE_REX_STATE` and
`ASSISTANT_FAKE_REX_LOG`. It implements the real Rex 1.0.2 CLI & JSON contracts
used by `bin/rex_backend.py`:

  api call server.status         whoami --json                 ls --json
  session inspect <sid> --json   session kill <sid>            new <label> --cwd <dir> --json [-- sh -c <cmd>]
  block call -s <sid> -b <bid> (process | title | program_resume_records | program_status)
  capture -s <sid> -b <bid> [--trim]
  send -s <sid> -b <bid> [--] <text>
  send-key -s <sid> -b <bid> <key>
  client ls --json               -C <cid> do session.select session_id=<sid>
  block focus -s <sid> <bid>     events [--json]
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "bin" / "rex_backend.py"


def _cli_main() -> None:
    state_file = Path(os.environ["ASSISTANT_FAKE_REX_STATE"])
    log_file = Path(os.environ["ASSISTANT_FAKE_REX_LOG"])

    def load_state():
        return json.loads(state_file.read_text())

    def save_state(state):
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        os.replace(tmp, state_file)

    def log_call(argv, client, autostart):
        entry = {
            "argv": argv,
            "client": client,
            "autostart": autostart,
            "env_context": {
                k: os.environ.get(k)
                for k in ("REX_SESSION", "REX_WINDOW", "REX_BLOCK", "REX_CLIENT")
                if k in os.environ
            },
        }
        with log_file.open("a") as f:
            f.write(json.dumps(entry) + "\n")

    def strip_global(argv):
        rest = []
        client = None
        autostart = True
        i = 0
        while i < len(argv):
            arg = argv[i]
            if arg == "--":
                rest.extend(argv[i:])
                break
            if arg.startswith("--autostart="):
                autostart = arg.split("=", 1)[1].lower() != "false"
                i += 1
            elif arg == "--autostart":
                autostart = True
                i += 1
            elif arg in ("-C", "--client") and i + 1 < len(argv):
                client = argv[i + 1]
                i += 2
            elif arg in ("-S", "--server", "--timeout", "--color") and i + 1 < len(argv):
                i += 2
            else:
                rest.append(arg)
                i += 1
        return rest, client, autostart

    def find_session(state, sid):
        for s in state.get("sessions", []):
            if s["session_id"] == sid or s.get("label") == sid:
                return s
        return None

    def find_block(state, sid, bid):
        s = find_session(state, sid)
        if not s:
            return None, None, None
        for w in s.get("windows", []):
            if not isinstance(w, dict):
                continue
            for layer in w.get("layers", []):
                if not isinstance(layer, dict):
                    continue
                for b in layer.get("blocks", []):
                    if isinstance(b, dict) and b.get("block_id") == bid:
                        return s, w, b
        return s, None, None

    def fail(msg, code=1):
        sys.stderr.write(msg + "\n")
        sys.exit(code)

    argv, client, autostart = strip_global(sys.argv[1:])
    log_call(argv, client, autostart)
    state = load_state()

    if state.get("server_down"):
        fail(state.get("server_down_message", "connection refused: rex server not running"))

    overrides = state.get("overrides") or {}
    key = " ".join(argv)
    if key in overrides:
        ov = overrides[key]
        if ov.get("stdout"):
            sys.stdout.write(ov["stdout"])
        if ov.get("stderr"):
            sys.stderr.write(ov["stderr"])
        sys.exit(ov.get("rc", 0))

    if argv[:3] == ["api", "call", "server.status"]:
        default_status = {"pid": 1234, "instance_id": "11111111-2222-3333-4444-555555555555"}
        sys.stdout.write(json.dumps(state.get("server_status", default_status)) + "\n")
        return

    if argv[:2] == ["api", "call"]:
        sid = None
        rest = []
        i = 2
        while i < len(argv):
            if argv[i] in ("-s", "--session") and i + 1 < len(argv):
                sid = argv[i + 1]
                i += 2
            else:
                rest.append(argv[i])
                i += 1
        method = rest[0] if rest else ""
        payload = json.loads(rest[1]) if len(rest) > 1 else {}
        if method == "session.set_label":
            target = find_session(state, sid or payload.get("session_id"))
            if not target:
                fail(f"session not found: {sid or payload.get('session_id')}")
            label = str(payload.get("label") or "")
            if len(label) > 128 or any(ord(ch) < 32 for ch in label):
                fail("bad_request: invalid label")
            target["label"] = label
            save_state(state)
            sys.stdout.write(json.dumps({"revision": 2}) + "\n")
            return
        fail(f"unknown api method: {method}")

    if argv[:1] == ["whoami"]:
        who = dict(state.get("whoami") or {})
        if not who:
            who = {"instance_id": state.get("server_status", {}).get("instance_id")}
            if os.environ.get("REX_BLOCK"):
                who["block_id"] = os.environ["REX_BLOCK"]
            if os.environ.get("REX_SESSION"):
                who["session_id"] = os.environ["REX_SESSION"]
        sys.stdout.write(json.dumps(who) + "\n")
        return

    if argv[:1] in (["ls"], ["list"]):
        sessions = [{"session_id": s["session_id"], "label": s.get("label", "")} for s in state.get("sessions", [])]
        sys.stdout.write(json.dumps({"sessions": sessions}) + "\n")
        return

    if argv[:2] == ["session", "inspect"] and len(argv) >= 3:
        s = find_session(state, argv[2])
        if not s:
            fail(f"session not found: {argv[2]}")
        sys.stdout.write(json.dumps(s) + "\n")
        return

    if argv[:2] == ["session", "kill"] and len(argv) >= 3:
        sid = argv[2]
        before = len(state.get("sessions", []))
        state["sessions"] = [s for s in state.get("sessions", []) if s["session_id"] != sid]
        if len(state["sessions"]) == before:
            fail(f"session not found: {sid}")
        save_state(state)
        return

    if argv[:1] == ["new"]:
        label = ""
        cwd = os.getcwd()
        cmd = []
        i = 1
        while i < len(argv):
            a = argv[i]
            if a == "--":
                cmd = argv[i + 1:]
                break
            if a in ("--cwd", "-c") and i + 1 < len(argv):
                cwd = argv[i + 1]
                i += 2
            elif a == "--json":
                i += 1
            elif a.startswith("-"):
                fail(f"Error: unknown flag: {a}")
            elif not label:
                label = a
                i += 1
            else:
                i += 1
        sid = f"session:{uuid.uuid4()}"
        wid = f"window:{uuid.uuid4()}"
        lid = f"layer:{uuid.uuid4()}"
        bid = f"block:{uuid.uuid4()}"
        new_session = {
            "session_id": sid,
            "label": label or "Terminal",
            "active_window_id": wid,
            "windows": [{
                "window_id": wid,
                "label": "Window 1",
                "focused_block_id": bid,
                "layers": [{
                    "layer_id": lid,
                    "kind": "tiled",
                    "blocks": [{
                        "block_id": bid,
                        "label": "shell",
                        "creator_name": "com.superlogical.terminal",
                        "flavor": "com.superlogical.terminal.shell",
                    }],
                }],
            }],
            "clients": state.get("clients", []),
        }
        state.setdefault("sessions", []).append(new_session)
        blocks_data = state.setdefault("blocks", {})
        blocks_data[bid] = {
            "title": {"title": label or "shell"},
            "process": {"foreground": {"pid": os.getpid(), "name": "zsh", "cwd": cwd}},
            "program_resume_records": {"records": []},
            "program_status": {"records": []},
            "screen": state.get("new_block_screen", ""),
            "buffer": "",
            "command": cmd,
            "transcript": state.get("new_block_transcript", ""),
        }
        save_state(state)
        sys.stdout.write(json.dumps({"session_id": sid, "label": label}) + "\n")
        return

    if argv[:2] == ["block", "call"]:
        sid = bid = method = None
        i = 2
        while i < len(argv):
            if argv[i] == "-s" and i + 1 < len(argv):
                sid = argv[i + 1]
                i += 2
            elif argv[i] == "-b" and i + 1 < len(argv):
                bid = argv[i + 1]
                i += 2
            else:
                method = argv[i]
                i += 1
        _, _, b = find_block(state, sid, bid)
        if not b:
            fail(f"block not found: {bid}")
        bdata = state.get("blocks", {}).get(bid, {})
        if method in bdata.get("method_errors", {}):
            fail(bdata["method_errors"][method])
        payload = bdata.get(method, {})
        if isinstance(payload, str):
            sys.stdout.write(payload)
        else:
            sys.stdout.write(json.dumps(payload) + "\n")
        return

    if argv[:2] == ["block", "focus"]:
        sid = bid = None
        i = 2
        while i < len(argv):
            if argv[i] == "-s" and i + 1 < len(argv):
                sid = argv[i + 1]
                i += 2
            else:
                bid = argv[i]
                i += 1
        _, w, b = find_block(state, sid, bid)
        if not b:
            fail(f"block not found: {bid}")
        w["focused_block_id"] = bid
        state["last_focused_block"] = bid
        save_state(state)
        return

    if argv[:1] == ["capture"]:
        sid = bid = None
        trim = False
        i = 1
        while i < len(argv):
            if argv[i] == "-s" and i + 1 < len(argv):
                sid = argv[i + 1]
                i += 2
            elif argv[i] == "-b" and i + 1 < len(argv):
                bid = argv[i + 1]
                i += 2
            elif argv[i] == "--trim":
                trim = True
                i += 1
            else:
                i += 1
        _, _, b = find_block(state, sid, bid)
        if not b:
            fail(f"block not found: {bid}")
        text = state.get("blocks", {}).get(bid, {}).get("screen", "")
        if trim:
            lines = text.splitlines()
            while lines and not lines[-1].strip():
                lines.pop()
            text = "\n".join(lines)
        sys.stdout.write(text + "\n")
        return

    if argv[:1] == ["send"]:
        sid = bid = None
        text_parts = []
        i = 1
        while i < len(argv):
            if argv[i] == "--":
                text_parts.extend(argv[i + 1:])
                break
            if argv[i] == "-s" and i + 1 < len(argv):
                sid = argv[i + 1]
                i += 2
            elif argv[i] == "-b" and i + 1 < len(argv):
                bid = argv[i + 1]
                i += 2
            else:
                text_parts.append(argv[i])
                i += 1
        _, _, b = find_block(state, sid, bid)
        if not b:
            fail(f"block not found: {bid}")
        bdata = state.setdefault("blocks", {}).setdefault(bid, {})
        chunk = " ".join(text_parts)
        bdata["buffer"] = bdata.get("buffer", "") + chunk
        bdata.setdefault("sent_chunks", []).append(chunk)
        save_state(state)
        return

    if argv[:1] == ["send-key"]:
        sid = bid = None
        keys = []
        i = 1
        while i < len(argv):
            if argv[i] == "-s" and i + 1 < len(argv):
                sid = argv[i + 1]
                i += 2
            elif argv[i] == "-b" and i + 1 < len(argv):
                bid = argv[i + 1]
                i += 2
            else:
                keys.append(argv[i])
                i += 1
        _, _, b = find_block(state, sid, bid)
        if not b:
            fail(f"block not found: {bid}")
        bdata = state.setdefault("blocks", {}).setdefault(bid, {})
        bdata.setdefault("sent_keys", []).extend(keys)
        if "enter" in keys:
            line = bdata.get("buffer", "")
            bdata["buffer"] = ""
            if line:
                prev = bdata.get("screen", "")
                bdata["screen"] = prev + ("\n" if prev else "") + f"agent read: {line}"
                transcript = bdata.get("transcript")
                if transcript:
                    tp = Path(transcript)
                    tp.parent.mkdir(parents=True, exist_ok=True)
                    with tp.open("a") as tf:
                        tf.write(json.dumps({
                            "type": "user", "sessionId": tp.stem,
                            "message": {"role": "user", "content": line},
                        }) + "\n")
        save_state(state)
        return

    if argv[:2] == ["client", "ls"]:
        sys.stdout.write(json.dumps({"clients": state.get("clients", [])}) + "\n")
        return

    if argv[:2] == ["do", "session.select"]:
        if not client:
            fail("missing -C client")
        target = next((a.split("=", 1)[1] for a in argv[2:] if a.startswith("session_id=")), None)
        if not find_session(state, target):
            fail(f"session not found: {target}")
        state["selected_session_id"] = target
        state["selected_client_id"] = client
        save_state(state)
        return

    fail(f"unknown fake rex command: {argv!r}", code=2)


class FakeRex:
    """In-folder fake `rex` CLI with inspectable JSON state and call log."""

    def __init__(self, folder: Path, monkeypatch=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.state_file = self.folder / "rex-state.json"
        self.log_file = self.folder / "rex-calls.jsonl"
        self.program = Path(__file__).resolve()
        self.save({
            "server_status": {
                "pid": 4242,
                "instance_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "session_count": 0,
            },
            "sessions": [],
            "blocks": {},
            "clients": [],
            "whoami": {},
            "overrides": {},
        })
        if monkeypatch is not None:
            monkeypatch.setenv("ASSISTANT_REX_BIN", str(self.program))
            monkeypatch.setenv("ASSISTANT_FAKE_REX_STATE", str(self.state_file))
            monkeypatch.setenv("ASSISTANT_FAKE_REX_LOG", str(self.log_file))
            for var in ("REX_BIN", "REX_BIN_DIR", "REX_SESSION", "REX_WINDOW", "REX_BLOCK", "REX_CLIENT"):
                monkeypatch.delenv(var, raising=False)

    def load(self) -> dict:
        return json.loads(self.state_file.read_text())

    def save(self, state: dict) -> None:
        self.state_file.write_text(json.dumps(state, indent=2))

    def calls(self) -> list:
        if not self.log_file.exists():
            return []
        return [json.loads(line) for line in self.log_file.read_text().splitlines() if line.strip()]

    def add_app_client(self, client_id: str = "client:01000000-0000-7000-8000-000000000001",
                       state: str = "connected") -> str:
        doc = self.load()
        doc.setdefault("clients", []).append({
            "client_id": client_id,
            "connection_state": state,
            "info": {"kind": "app", "name": "Rex", "platform": "macos"},
        })
        self.save(doc)
        return client_id

    def add_session(self, label: str, *, cwd: str = "", title: str = "", screen: str = "",
                    session_id: str = "", window_id: str = "", block_id: str = "",
                    empty: bool = False, pid: int = 0, flavor: str = "com.superlogical.terminal.shell",
                    creator_name: str = "com.superlogical.terminal",
                    resume_records: list = None, status_records: list = None) -> tuple:
        """Add one Rex session (with one window + one block unless `empty=True`). Returns (sid, wid, bid)."""
        doc = self.load()
        sid = session_id or f"session:{uuid.uuid4()}"
        wid = "" if empty else (window_id or f"window:{uuid.uuid4()}")
        bid = "" if empty else (block_id or f"block:{uuid.uuid4()}")
        windows = []
        if not empty:
            windows.append({
                "window_id": wid,
                "label": "Window 1",
                "focused_block_id": bid,
                "layers": [{
                    "layer_id": f"layer:{uuid.uuid4()}",
                    "kind": "tiled",
                    "blocks": [{
                        "block_id": bid,
                        "label": "shell",
                        "creator_name": creator_name,
                        "flavor": flavor,
                    }],
                }],
            })
            doc.setdefault("blocks", {})[bid] = {
                "title": {"title": title or label},
                "process": {"foreground": {"pid": pid, "name": "zsh", "cwd": cwd}} if pid or cwd else {},
                "program_resume_records": {"records": resume_records or []},
                "program_status": {"records": status_records or []},
                "screen": screen,
                "buffer": "",
            }
        doc.setdefault("sessions", []).append({
            "session_id": sid,
            "label": label,
            "active_window_id": wid or None,
            "windows": windows,
            "clients": doc.get("clients", []),
        })
        doc["server_status"]["session_count"] = len(doc["sessions"])
        self.save(doc)
        return sid, wid, bid

    def set_block(self, block_id: str, **fields) -> None:
        doc = self.load()
        bdata = doc.setdefault("blocks", {}).setdefault(block_id, {})
        bdata.update(fields)
        self.save(doc)


if __name__ == "__main__":
    _cli_main()
