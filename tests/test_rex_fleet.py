"""Assistant's own scripts, as they are, running a fleet kept in Rex.

Every test configures `{"sessions": {"backend": "rex"}}` in `~/.assistant/config.json`
and runs against the hermetic `FakeRex` CLI (`tests/rex_fakes.py`). Nothing stubs the
session CLI: pulse, cmux-send, world-scanner, busy_ws, comms_session, build-ws-context,
cmux-watcher, render-assistant-page, write-receipt, memory_seeds, workspace-peek,
assistant-doctor, and work_queue/server all execute `bin/rex_backend.py` directly.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import pty
import re
import shutil
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest

import agent_session
import busy_ws
import comms_lib
import comms_session
import rex_backend as rb
from rex_fakes import BACKEND, FakeRex
from work_queue import server as wq_server
from work_queue_fakes import calls, fake_tool, wq  # noqa: F401 - `wq` is a fixture

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def rex_home(tmp_path, monkeypatch):
    """A home configured to keep sessions in Rex, backed by a hermetic FakeRex."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CMUX_BIN", raising=False)
    monkeypatch.delenv("ASSISTANT_SESSION_BACKEND", raising=False)
    (tmp_path / ".assistant").mkdir()
    (tmp_path / ".assistant" / "config.json").write_text(
        json.dumps({"mode": "pro", "sessions": {"backend": "rex"}}))
    (tmp_path / ".claude" / "cache").mkdir(parents=True)
    (tmp_path / "work").mkdir()
    fake = FakeRex(tmp_path / "fake-rex", monkeypatch)
    return tmp_path, fake


def backend(argv: list) -> str:
    done = subprocess.run([sys.executable, str(BACKEND), *argv], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def load(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "bin" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[name]
    return module


def script(home: Path, name: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(REPO / "bin" / name), *args],
        capture_output=True, text=True,
        env={**os.environ, "HOME": str(home)},
        timeout=60,
    )


# ── starting a task (pulse.dispatch_todo) ─────────────────────────────────────

def test_the_pulse_starts_a_task_in_rex_and_delivers_the_instruction(rex_home, monkeypatch):
    home, fake = rex_home
    pulse = load("pulse.py", "pulse_on_rex")
    assert pulse.CMUX_BIN == str(BACKEND)
    pulse.SPAWN_PROMPT_DIR = home / "spawn-prompts"
    pulse.DISPATCH_CLASSIFICATION_PROMPT = home / "missing-rules.md"
    pulse.DISPATCH_CWD = home / "work"
    pulse.TODO_PATH.parent.mkdir(parents=True, exist_ok=True)
    pulse.TODO_PATH.write_text(json.dumps({"items": [
        {"id": "td-1", "title": "Fix the flaky test", "status": "open", "autoDispatch": True, "source": "todo"},
    ]}))
    transcript = agent_session.confirm_dir(agent_session.CLAUDE, home / "work", home=home) / "sess-rex-1.jsonl"
    doc = fake.load()
    doc["new_block_screen"] = "Claude Code v9.9.9\n  ⏵⏵ bypass permissions on (shift+tab to cycle)"
    doc["new_block_transcript"] = str(transcript)
    fake.save(doc)
    monkeypatch.setattr(agent_session, "launch_command", lambda agent, home=None, **k: "claude")
    monkeypatch.setattr(agent_session, "available_or_claude", lambda agent: agent)

    assert pulse.dispatch_todo("td-1") is True

    (ws,) = [w for window in rb.tree()["windows"] for w in window["workspaces"]]
    ws_ref = ws["ref"]
    assert ws["title"] == "td-1: Fix the flaky test" and re.fullmatch(r"workspace:[1-9][0-9]{11}", ws_ref)
    task = json.loads(pulse.TODO_PATH.read_text())["items"][0]
    assert (task["status"], task["dispatchedWs"]) == ("in-progress", ws_ref)
    (prompt,) = (home / "spawn-prompts").glob("prompt-dispatch-td-1-*.md")
    instruction = f"Read {prompt} in full and execute every instruction in it."
    assert f"agent read: {instruction}" in backend(["read-screen", "--workspace", ws_ref])
    typed = [json.loads(line) for line in transcript.read_text().splitlines()]
    assert [record["message"]["content"] for record in typed] == [instruction]


def test_a_task_is_not_started_when_rex_is_down(rex_home, monkeypatch):
    home, fake = rex_home
    doc = fake.load()
    doc["server_down"] = True
    fake.save(doc)
    pulse = load("pulse.py", "pulse_rex_down")
    pulse.TODO_PATH.parent.mkdir(parents=True, exist_ok=True)
    pulse.TODO_PATH.write_text(json.dumps({"items": [
        {"id": "td-1", "title": "Fix it", "status": "open", "autoDispatch": True, "source": "todo"},
    ]}))
    assert pulse.dispatch_todo("td-1") is False
    assert json.loads(pulse.TODO_PATH.read_text())["items"][0]["status"] == "open"


# ── nudging, peeking, titles ──────────────────────────────────────────────────

def test_cmux_send_types_into_a_rex_session_and_logs_it(rex_home):
    home, fake = rex_home
    sid, _, bid = fake.add_session("td-2: Stalled work", cwd=str(home / "work"), pid=os.getpid())
    ws_ref, surf_ref = rb._stable_ref("workspace", sid), rb._stable_ref("surface", bid)
    sent = script(home, "cmux-send.py", "--ws", ws_ref, "--text", "continue please", "--enter",
                  "--post-send-wait", "0")
    assert sent.returncode == 0, sent.stdout + sent.stderr
    record = json.loads(sent.stdout)
    surface = rb.tree()["windows"][0]["workspaces"][0]["panes"][0]["surfaces"][0]
    assert (record["outcome"], record["target_ws_title"]) == ("sent", "td-2: Stalled work")
    assert (record["target_surface_id"], record["target_surface_ref"]) == (surface["id"], surf_ref)
    assert "agent read: continue please" in backend(["read-screen", "--workspace", ws_ref])

    gone = script(home, "cmux-send.py", "--ws", "workspace:999999999999", "--text", "hello", "--post-send-wait", "0")
    assert (gone.returncode, json.loads(gone.stdout)["outcome"]) == (1, "no_terminal_surface")


def test_workspace_peek_renderer_receipt_and_memory_seeds_read_rex(rex_home):
    home, fake = rex_home
    sid, _, bid = fake.add_session("td-3: A title to show", cwd=str(home / "work"), screen="peeked-line-33")
    ws_ref, surf_ref = rb._stable_ref("workspace", sid), rb._stable_ref("surface", bid)
    peeked = json.loads(script(home, "tools/workspace-peek.py", "--ws", ws_ref, "--lines", "20").stdout)
    assert peeked["surface_ref"] == surf_ref and "peeked-line-33" in peeked["screen_text"]
    assert "error" in json.loads(script(home, "tools/workspace-peek.py", "--ws", "workspace:999999999999").stdout)

    page = load("render-assistant-page.py", "render_page_on_rex")
    assert page._cmux_workspaces()[ws_ref]["title"] == "td-3: A title to show"
    assert load("tools/write-receipt.py", "write_receipt_on_rex").cmux_title(ws_ref) == "td-3: A title to show"
    assert load("tools/memory_seeds.py", "memory_seeds_on_rex")._cmux_workspaces() == {
        ws_ref: "td-3: A title to show",
    }


# ── monitoring: world-scanner, busy_ws, build-ws-context, cmux-watcher ────────

def test_world_scanner_verifies_a_live_agent_session_in_rex(rex_home):
    home, fake = rex_home
    stand_in = home / "bin-agent" / "claude"
    stand_in.parent.mkdir(parents=True)
    on_mac = sys.platform == "darwin"
    stand_in.symlink_to(shutil.which("sleep") if on_mac else sys.executable)
    cmd = [str(stand_in), "60"] if on_mac else [str(stand_in), "-c", "import time; time.sleep(60)"]

    master, slave = pty.openpty()

    def attach_ctty():
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, preexec_fn=attach_ctty)
    os.close(slave)
    try:
        now_iso = rb._iso(time.time())
        sid = "aaaaaaaa-1111-2222-3333-444444444444"
        sid1, _, _ = fake.add_session("notes", cwd=str(home / "work"))
        sid2, _, _ = fake.add_session(
            "td-4: Agent at work", cwd=str(home / "work"), pid=proc.pid,
            resume_records=[{
                "owner": {"pid": proc.pid, "name": "claude"},
                "program": "claude",
                "cwd": str(home / "work"),
                "reported_at": now_iso,
                "chosen": True,
                "command": ["claude", f"--resume={sid}"],
            }],
            status_records=[{"state": "working", "updated_at": now_iso}],
        )
        ws1_ref, ws2_ref = rb._stable_ref("workspace", sid1), rb._stable_ref("workspace", sid2)
        scanned = script(home, "world-scanner.py")
        assert scanned.returncode == 0, scanned.stderr
        world = json.loads((home / ".claude" / "cache" / "world.json").read_text())
        by_ref = {ws["ws_ref"]: ws for ws in world["workspaces"]}
        assert (by_ref[ws1_ref]["title"], by_ref[ws2_ref]["title"]) == ("notes", "td-4: Agent at work")
        (session,) = world["live_sessions"]
        assert (session["session_id"], session["provider"], session["pid"]) == (sid, "claude", proc.pid)
        assert (session["ws_ref"], session["identity_status"]) == (ws2_ref, "verified")
        assert by_ref[ws1_ref]["surfaces"][0]["session_id"] is None
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        os.close(master)


def test_busy_ws_and_build_ws_context_read_rex_sessions(rex_home):
    home, fake = rex_home
    sid = "bbbbbbbb-1111-2222-3333-444444444444"
    transcript = agent_session.confirm_dir(agent_session.CLAUDE, home / "work", home=home) / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({
        "type": "user", "sessionId": sid, "message": {"role": "user", "content": "hello"},
    }) + "\n")

    fake.add_session("idle-ws", cwd=str(home / "work"))
    sid2, _, bid = fake.add_session(
        "td-5: Observed", cwd=str(home / "work"), pid=os.getpid(),
        screen="Claude Code v9.9.9\n  ⏵⏵ bypass permissions on",
        resume_records=[{
            "owner": {"pid": os.getpid(), "name": "claude"},
            "program": "claude",
            "cwd": str(home / "work"),
            "reported_at": rb._iso(time.time()),
            "chosen": True,
            "command": ["claude", "--resume", sid],
        }],
        status_records=[{"state": "working", "updated_at": rb._iso(time.time())}],
    )
    ws2_ref = rb._stable_ref("workspace", sid2)
    assert busy_ws.busy_refs() == {ws2_ref}

    old = time.time() - 7200
    os.utime(transcript, (old, old))
    fake.set_block(
        bid,
        program_resume_records={"records": [{
            "owner": {"pid": os.getpid(), "name": "claude"}, "program": "claude",
            "cwd": str(home / "work"), "reported_at": rb._iso(old), "chosen": True,
            "command": ["claude", "--resume", sid],
        }]},
        program_status={"records": [{"state": "idle", "updated_at": rb._iso(old)}]},
    )
    assert busy_ws.busy_refs() == set()

    context = load("build-ws-context.py", "build_ws_context_on_rex")
    before = context.workspace_identity_snapshot(ws2_ref)
    resolved = context.resolve_workspace_screen_and_transcript(ws2_ref)
    assert resolved["transcript_path"] == str(transcript)
    assert "Claude Code v9.9.9" in resolved["screen_text"]
    identity = context.observation_identity(
        ws2_ref, before, context.workspace_identity_snapshot(ws2_ref), resolved, time.time(),
    )
    surface = rb.tree()["windows"][0]["workspaces"][1]["panes"][0]["surfaces"][0]
    assert identity["observed_sessions"] == [{"surface_id": surface["id"], "provider": "claude", "session_id": sid}]


def test_cmux_watcher_resolves_and_streams_rex_events(rex_home):
    home, fake = rex_home
    sid = "dddddddd-1111-2222-3333-444444444444"
    rex_sid, _, bid = fake.add_session(
        "td-7: Needs you", cwd=str(home / "work"), screen="waiting on approval",
        resume_records=[{"program": "copilot", "cwd": str(home / "work"), "command": ["copilot", f"--resume={sid}"]}],
        status_records=[{"state": "working"}],
    )
    ws_ref = rb._stable_ref("workspace", rex_sid)
    watcher = load("cmux-watcher.py", "cmux_watcher_on_rex")
    ws = rb.tree()["windows"][0]["workspaces"][0]
    resolver = watcher.WsRefResolver()
    assert (resolver.resolve(ws["id"]), resolver.title(ws["id"])) == (ws_ref, "td-7: Needs you")
    assert watcher.cmux_available() is True
    assert "waiting on approval" in watcher.read_screen(ws["id"])

    stop = threading.Event()

    def flip_status():
        blocked = False
        while not stop.wait(rb.EVENTS_POLL_SEC + 0.4):
            blocked = not blocked
            fake.set_block(bid, program_status={"records": [
                {"state": "blocked", "kind": "permission"} if blocked else {"state": "working"},
            ]})

    threading.Thread(target=flip_status, daemon=True).start()
    heard = []
    stream = watcher.stream_events(stop_flag=stop.is_set)
    listener = threading.Thread(target=lambda: heard.append(next(stream)), daemon=True)
    listener.start()
    listener.join(timeout=20)
    stop.set()
    stream.close()
    assert heard, "no Rex event arrived"
    assert watcher.classify_event(heard[0]) == {
        "signal": "needs_input",
        "request_id": heard[0]["payload"]["_opencode_request_id"],
        "workspace_id": ws["id"],
        "cwd": str(home / "work"),
        "session_id": sid,
        "event_name": "agent.hook.Notification",
    }


# ── comms daemon, work queue focus, and assistant-doctor ──────────────────────

def test_comms_daemon_probes_lists_reads_and_closes_rex_workspaces(rex_home):
    home, fake = rex_home
    paths = comms_lib.Paths.from_env()
    assert str(paths.cmux_bin) == str(BACKEND)
    sid1, _, _ = fake.add_session(comms_session.SESSION_TITLE, screen="warm-ready")
    sid2, _, _ = fake.add_session("td-8: User work", screen="user-work")
    ws1_ref, ws2_ref = rb._stable_ref("workspace", sid1), rb._stable_ref("workspace", sid2)
    assert comms_session.probe_workspace(paths, ws1_ref) == comms_session.ALIVE
    assert comms_session.probe_workspace(paths, "workspace:999999999999") == comms_session.GONE
    listed = comms_session.list_workspaces_all_windows(paths)
    assert comms_session.ref_listed(listed, ws1_ref) and comms_session.ref_listed(listed, ws2_ref)
    assert "user-work" in comms_lib.cmux_read_screen(paths, ws2_ref)
    assert comms_lib.cmux_read_screen(paths, "workspace:999999999999").startswith("(cmux read-screen failed rc=1")
    notes = []
    comms_session.close_own_workspace(paths, ws2_ref, log=notes.append)
    assert notes == [f"skip close {ws2_ref}: not a '{comms_session.SESSION_TITLE}' workspace (ref reissued?)"]
    comms_session.close_own_workspace(paths, ws1_ref, log=notes.append)
    assert notes[-1] == f"closed prior warm workspace {ws1_ref}"
    assert len(rb.tree()["windows"][0]["workspaces"]) == 1


def test_work_queue_open_workspace_selects_rex_session_and_never_opens_cmux_app(wq, monkeypatch):
    (wq.home / ".assistant").mkdir(exist_ok=True)
    (wq.home / ".assistant" / "config.json").write_text(json.dumps({"mode": "pro", "sessions": {"backend": "rex"}}))
    monkeypatch.delenv("CMUX_BIN", raising=False)
    monkeypatch.delenv("ASSISTANT_SESSION_BACKEND", raising=False)
    fake = FakeRex(wq.home / "fake-rex", monkeypatch)
    fake_tool(wq.bin, "open", [("-b com.cmuxterm.app", "")])
    fake.add_session("elsewhere")
    sid, _, bid = fake.add_session("td-060: Fix the ruler")
    ws_ref = rb._stable_ref("workspace", sid)
    wq.todo.write_text(json.dumps({"items": [
        {"id": "td-060", "dispatchedWs": ws_ref},
        {"id": "td-061", "dispatchedWs": "workspace:999999999999"},
    ]}))

    # Closed / unknown workspace returns HTTP 404 (not 502).
    missing = wq_server.focus_workspace({"id": "td-061"})
    assert missing[0] == 404

    refused = wq_server.focus_workspace({"id": "td-060"})
    assert refused[0] == 502 and "no Rex app client is connected" in refused[1]["error"]

    fake.add_app_client()
    assert wq_server.focus_workspace({"id": "td-060"}) == (200, {"workspace": ws_ref, "window": "window:1"})
    assert fake.load()["selected_session_id"] == sid
    assert fake.load()["last_focused_block"] == bid
    assert calls(wq.bin, "open") == []


def test_doctor_checks_rex_and_skips_copilot_cmux_hooks_in_rex_mode(rex_home, monkeypatch):
    home, fake = rex_home
    doctor = load("assistant-doctor.py", "assistant_doctor_on_rex")
    found = doctor.check_cmux()
    assert (found.name, found.status, found.core) == ("rex", "PASS", True)
    assert found.detail == "sessions are kept in Rex (ping ok)"

    # Copilot cmux hooks are skipped when sessions are kept in Rex (Rex reads Copilot natively).
    monkeypatch.setattr(doctor.agent_session, "copilot_chosen", lambda: True)
    hooks_rex = doctor.check_copilot_hooks()
    assert (hooks_rex.name, hooks_rex.status) == ("copilot cmux hooks", "SKIP")
    assert "Rex" in hooks_rex.detail

    doc = fake.load()
    doc["server_down"] = True
    fake.save(doc)
    down = doctor.check_cmux()
    assert (down.name, down.status, down.core) == ("rex", "FAIL", True)
    assert "sessions are kept in Rex, and it doesn't answer:" in down.detail
    assert "ASSISTANT_REX_BIN" in down.remedy

    # With backend back on cmux, doctor runs the cmux check and the cmux Copilot hooks check.
    monkeypatch.setenv("ASSISTANT_SESSION_BACKEND", "cmux")
    assert doctor.check_cmux().name == "cmux app"
    assert doctor.check_copilot_hooks().status == "FAIL"
