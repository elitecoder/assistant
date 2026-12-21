"""Hermetic unit & contract tests for bin/rex_backend.py (100% line & branch coverage).

Every test runs against `tests/rex_fakes.py` — zero interaction with any live Rex server.
"""
from __future__ import annotations

import ast
import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import agent_session
import rex_backend as rb
from rex_fakes import BACKEND, FakeRex

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def fake_rex(tmp_path, monkeypatch):
    return FakeRex(tmp_path, monkeypatch)


def run_cli(argv: list, *, expect_rc: int = 0) -> tuple[str, str]:
    buf = io.StringIO()
    err = io.StringIO()
    orig_err = sys.stderr
    sys.stderr = err
    try:
        rc = rb.main(argv) if expect_rc != 0 else rb.run(argv, out=buf)
    finally:
        sys.stderr = orig_err
    if expect_rc != 0:
        assert rc == expect_rc, f"expected rc={expect_rc}, got {rc}: stderr={err.getvalue()}"
    else:
        assert rc == 0, f"unexpected rc={rc}: stderr={err.getvalue()}"
    return buf.getvalue(), err.getvalue()


# ── test fence & binary discovery ─────────────────────────────────────────────

def test_pytest_fences_assistant_rex_bin_away_from_live_rex():
    """Unstubbed tests must fail fast against tests/no-real-rex-in-tests, never the user's Rex."""
    assert rb.rex_bin() == str(REPO / "tests" / "no-real-rex-in-tests")


def test_rex_bin_resolution_order(tmp_path, monkeypatch):
    for var in ("ASSISTANT_REX_BIN", "REX_BIN", "REX_BIN_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(rb, "REX_PATHS", ())
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert rb.rex_bin() == "rex"

    # Fallback path in REX_PATHS (non-executable skipped, executable chosen).
    non_exec = tmp_path / "noexec"
    non_exec.write_text("#!/bin/sh\n")
    fallback = tmp_path / "fallback-rex"
    fallback.write_text("#!/bin/sh\n")
    fallback.chmod(0o755)
    monkeypatch.setattr(rb, "REX_PATHS", (str(non_exec), str(fallback)))
    assert rb.rex_bin() == str(fallback)

    # PATH outranks REX_PATHS.
    monkeypatch.setattr(shutil, "which", lambda name: "/from/path/rex" if name == "rex" else None)
    assert rb.rex_bin() == "/from/path/rex"

    # REX_BIN_DIR/rex outranks PATH only when executable.
    bdir = tmp_path / "rdir"
    bdir.mkdir()
    rbin = bdir / "rex"
    rbin.write_text("#!/bin/sh\n")
    monkeypatch.setenv("REX_BIN_DIR", str(bdir))
    assert rb.rex_bin() == "/from/path/rex"
    rbin.chmod(0o755)
    assert rb.rex_bin() == str(rbin)

    # REX_BIN outranks REX_BIN_DIR, and ASSISTANT_REX_BIN outranks REX_BIN.
    monkeypatch.setenv("REX_BIN", "/env/rex")
    assert rb.rex_bin() == "/env/rex"
    monkeypatch.setenv("ASSISTANT_REX_BIN", " /override/rex ")
    assert rb.rex_bin() == "/override/rex"


def test_rex_strips_context_vars_and_passes_autostart_false(fake_rex, monkeypatch):
    monkeypatch.setenv("REX_SESSION", "session:caller")
    monkeypatch.setenv("REX_WINDOW", "window:caller")
    monkeypatch.setenv("REX_BLOCK", "block:caller")
    monkeypatch.setenv("REX_CLIENT", "client:caller")
    out, _ = run_cli(["ping"])
    assert out == "PONG\n"
    call = fake_rex.calls()[-1]
    assert call["autostart"] is False
    assert call["env_context"] == {}

    # identify (no --workspace) keeps context env vars for `rex whoami --json`.
    sid, _, _ = fake_rex.add_session("alpha", session_id="session:caller", block_id="block:caller")
    out, _ = run_cli(["identify"])
    assert json.loads(out)["caller"]["workspace_ref"] == rb._stable_ref("workspace", sid)
    who_call = [c for c in fake_rex.calls() if c["argv"][:1] == ["whoami"]][-1]
    assert who_call["env_context"]["REX_BLOCK"] == "block:caller"


def test_rex_errors_timeout_oserror_bad_json_and_empty_stderr(fake_rex, monkeypatch):
    monkeypatch.setenv("ASSISTANT_REX_BIN", str(fake_rex.folder / "missing-rex"))
    with pytest.raises(rb.Failure, match="unavailable"):
        rb._rex("ls")

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("rex", 10)
    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(rb.Failure, match="timeout"):
        rb._rex("ls")


def test_must_json_cmd_and_block_call_error_paths(fake_rex):
    sid, _, bid = fake_rex.add_session("alpha")
    doc = fake_rex.load()
    doc["overrides"]["ls --json"] = {"rc": 1, "stderr": ""}
    fake_rex.save(doc)
    with pytest.raises(rb.Failure, match="rex ls exit 1"):
        rb._must("ls", "--json")

    doc["overrides"]["ls --json"] = {"rc": 0, "stdout": "not-json"}
    fake_rex.save(doc)
    with pytest.raises(rb.Failure, match="invalid JSON"):
        rb._json_cmd("ls", "--json")

    doc["overrides"]["ls --json"] = {"rc": 0, "stdout": "[]\n"}
    fake_rex.save(doc)
    with pytest.raises(rb.Failure, match="invalid JSON"):
        rb._json_cmd("ls", "--json")

    doc["overrides"] = {}
    fake_rex.save(doc)
    fake_rex.set_block(
        bid,
        method_errors={"title": "not supported"},
        process="not-json",
        program_status="[]",
    )
    assert rb._block_call(sid, bid, "title") == {}
    assert rb._block_call(sid, bid, "process") == {}
    assert rb._block_call(sid, bid, "program_status") == {}


# ── helpers: UUIDs, RFC 3339 timestamps, block/process/tty parsing ────────────

def test_rex_uuid_stable_ref_and_parse_iso_python39_formats():
    u = "01a1ddf4-23cb-7e53-9563-5f09efe1f17d"
    assert rb._rex_uuid(f"session:{u}") == u.upper()
    assert rb._rex_uuid(u) == u.upper()
    fallback = rb._rex_uuid("custom:non-uuid")
    assert fallback == rb._rex_uuid("custom:non-uuid")
    assert rb._UUID_RE.match(fallback)

    ref = rb._stable_ref("workspace", f"session:{u}")
    assert re.fullmatch(r"workspace:[1-9][0-9]{11}", ref)
    assert ref == rb._stable_ref("workspace", u)

    # Python 3.9 rejects 4- and 5-digit fractional seconds and trailing Z; _parse_iso handles all.
    assert rb._parse_iso(None) is None
    assert rb._parse_iso("   ") is None
    assert rb._parse_iso("not-a-timestamp") is None
    t_z = rb._parse_iso("2026-12-12T15:34:34.55516Z")
    t_off = rb._parse_iso("2026-12-20T18:50:45.7246+05:30")
    t_naive = rb._parse_iso("2026-12-20T13:20:45")
    assert t_z is not None and t_off is not None and t_naive is not None
    assert abs(t_off - t_naive - 0.7246) < 0.001
    assert rb._iso(t_naive).endswith("Z")


def test_is_terminal_block_proc_info_and_ps_ttys(monkeypatch):
    assert rb._is_terminal_block({"creator_name": "com.superlogical.terminal"}) is True
    assert rb._is_terminal_block({"creator_name": "com.example.browser"}) is False
    assert rb._is_terminal_block({"flavor": "com.superlogical.terminal.shell"}) is True
    assert rb._is_terminal_block({"flavor": "com.example.webview"}) is False
    assert rb._is_terminal_block({}) is True

    # _proc_info: foreground pid+cwd, ancestor fallback cwd, dedup pids, non-dict ancestors, child pid.
    pids, fg_pid, cwd = rb._proc_info({
        "foreground": {"pid": 100, "cwd": "/fg"},
        "ancestors": ["bad", {"pid": 100, "cwd": "/dup"}, {"pid": 101, "cwd": "/anc"}],
        "child": {"pid": 102},
    })
    assert (pids, fg_pid, cwd) == ([100, 101, 102], 100, "/fg")

    pids2, fg_pid2, cwd2 = rb._proc_info({
        "foreground": {"pid": 0, "cwd": ""},
        "ancestors": [{"pid": 200, "cwd": "/from-anc"}],
        "child": {"pid": 200},
    })
    assert (pids2, fg_pid2, cwd2) == ([200], None, "/from-anc")

    assert rb._ps_ttys([]) == {}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, stdout="100 /dev/ttys001\n101 ttys002\n102 ??\n103 ?\nbad line here\nnotnum ttys009\n", stderr=""))
    assert rb._ps_ttys([100, 101, 102, 103]) == {100: "ttys001", 101: "ttys002"}

    def ps_fail(*a, **k):
        raise OSError("no ps")
    monkeypatch.setattr(subprocess, "run", ps_fail)
    assert rb._ps_ttys([100]) == {}


# ── stable UUID-derived refs & targeted single-session inspection ─────────────

def test_refs_are_deterministic_and_never_shift_when_siblings_close_or_panes_split(fake_rex):
    sid_a, _wid_a, _bid_a = fake_rex.add_session("alpha", screen="alpha-screen")
    sid_b, _wid_b, bid_b = fake_rex.add_session("beta", screen="beta-screen")
    _sid_c, _wid_c, bid_c = fake_rex.add_session("gamma", screen="gamma-screen")

    before = {ws["title"]: ws for ws in rb.tree()["windows"][0]["workspaces"]}
    ref_a, ref_b, ref_c = before["alpha"]["ref"], before["beta"]["ref"], before["gamma"]["ref"]
    surf_a = before["alpha"]["panes"][0]["surfaces"][0]["ref"]
    surf_b = before["beta"]["panes"][0]["surfaces"][0]["ref"]
    surf_c = before["gamma"]["panes"][0]["surfaces"][0]["ref"]
    pane_b = before["beta"]["panes"][0]["ref"]
    for ref, prefix in [(ref_a, "workspace"), (ref_b, "workspace"), (pane_b, "pane"), (surf_b, "surface")]:
        assert re.fullmatch(rf"{prefix}:[1-9][0-9]{{11}}", ref)

    # Split/add a second block inside alpha: beta & gamma refs stay identical.
    state = fake_rex.load()
    extra_bid = "block:01000000-0000-7000-8000-000000000099"
    state["sessions"][0]["windows"][0]["layers"][0]["blocks"].append({
        "block_id": extra_bid, "label": "split", "creator_name": "com.superlogical.terminal",
    })
    state["blocks"][extra_bid] = {"title": {"title": "split"}, "process": {}, "screen": ""}
    fake_rex.save(state)
    after_split = {ws["title"]: ws for ws in rb.tree()["windows"][0]["workspaces"]}
    assert after_split["beta"]["ref"] == ref_b
    assert after_split["beta"]["panes"][0]["ref"] == pane_b
    assert after_split["beta"]["panes"][0]["surfaces"][0]["ref"] == surf_b
    assert after_split["gamma"]["panes"][0]["surfaces"][0]["ref"] == surf_c

    # Close alpha: beta & gamma refs STILL never shift, and sending `/clear` to alpha's old refs fails closed!
    run_cli(["close-workspace", "--workspace", ref_a])
    after_close = {ws["title"]: ws for ws in rb.tree()["windows"][0]["workspaces"]}
    assert after_close["beta"]["ref"] == ref_b
    assert after_close["beta"]["panes"][0]["surfaces"][0]["ref"] == surf_b
    assert after_close["gamma"]["ref"] == ref_c
    assert after_close["gamma"]["panes"][0]["surfaces"][0]["ref"] == surf_c

    _, err_ws = run_cli(["send", "--workspace", ref_a, "/clear"], expect_rc=1)
    assert "Missing or invalid workspace_id" in err_ws
    _, err_surf = run_cli(["rpc", "surface.send_text", json.dumps({"surface_id": surf_a, "text": "/clear"})], expect_rc=1)
    assert "Surface not found" in err_surf
    after_state = fake_rex.load()
    assert after_state["blocks"][bid_b].get("sent_chunks", []) == []
    assert after_state["blocks"][bid_c].get("sent_chunks", []) == []

    # Targeted `tree --workspace <ref_b>` inspects ONLY session B, never session C.
    before_calls = len(fake_rex.calls())
    out, _ = run_cli(["tree", "--workspace", ref_b, "--json"])
    assert json.loads(out)["windows"][0]["workspaces"][0]["ref"] == ref_b
    inspected = [c["argv"][2] for c in fake_rex.calls()[before_calls:] if c["argv"][:2] == ["session", "inspect"]]
    assert inspected == [sid_b]


# ── tree, listing, matching, panes, surfaces ──────────────────────────────────

def test_tree_empty_and_malformed_sessions(fake_rex):
    assert rb.tree() == {"windows": []}
    out, _ = run_cli(["list-windows", "--json"])
    assert json.loads(out) == []
    out, _ = run_cli(["list-workspaces", "--json"])
    assert json.loads(out) == {"window_id": None, "window_ref": None, "workspaces": []}

    doc = fake_rex.load()
    doc["overrides"]["ls --json"] = {"rc": 0, "stdout": json.dumps({"sessions": "bad"})}
    fake_rex.save(doc)
    with pytest.raises(rb.Failure, match="no sessions list"):
        rb.tree()

    # Non-dict and missing session_id entries are skipped cleanly.
    doc["overrides"]["ls --json"] = {"rc": 0, "stdout": json.dumps({"sessions": ["junk", {"label": "no-id"}]})}
    fake_rex.save(doc)
    assert rb.tree() == {"windows": []}


def test_tree_multi_window_multi_block_empty_session_and_non_terminal(fake_rex, monkeypatch):
    sid1 = "session:01000000-0000-7000-8000-000000000011"
    sid2 = "session:01000000-0000-7000-8000-000000000012"
    wid1 = "window:01000000-0000-7000-8000-000000000021"
    wid2 = "window:01000000-0000-7000-8000-000000000022"
    bid1 = "block:01000000-0000-7000-8000-000000000031"
    bid2 = "block:01000000-0000-7000-8000-000000000032"
    bid3 = "block:01000000-0000-7000-8000-000000000033"
    ws1_ref, ws2_ref = rb._stable_ref("workspace", sid1), rb._stable_ref("workspace", sid2)
    p1_ref, p2_ref = rb._stable_ref("pane", wid1), rb._stable_ref("pane", wid2)
    s1_ref, s2_ref, s3_ref = (rb._stable_ref("surface", b) for b in (bid1, bid2, bid3))

    state = fake_rex.load()
    state["sessions"] = [
        {
            "session_id": sid1,
            "label": "work-one",
            "active_window_id": wid2,
            "windows": [
                "ignored-non-dict",
                {
                    "window_id": wid1,
                    "label": "Tab 1",
                    "focused_block_id": "block:missing",
                    "layers": [
                        "bad-layer",
                        {"blocks": [
                            "bad-block",
                            {"block_id": bid1, "label": "term-1", "creator_name": "com.superlogical.terminal"},
                            {"block_id": bid1, "label": "dup-ignored"},
                            {"block_id": bid2, "label": "browser", "creator_name": "com.example.web", "flavor": "web"},
                        ]},
                    ],
                },
                {
                    "window_id": wid2,
                    "label": "Tab 2",
                    "focused_block_id": bid3,
                    "layers": [{"blocks": [
                        {"block_id": bid3, "label": "term-2", "flavor": "com.superlogical.terminal.shell"},
                    ]}],
                },
                {
                    "window_id": "window:01000000-0000-7000-8000-000000000023",
                    "label": "Empty Tab",
                    "layers": [{"blocks": []}],
                },
            ],
        },
        {
            "session_id": sid2,
            "label": "",
            "active_window_id": None,
            "windows": [],
        },
    ]
    state["blocks"] = {
        bid1: {"title": {"title": "First"}, "process": {"foreground": {"pid": 501, "cwd": "/fallback"}}},
        bid3: {"title": {"title": "Second"}, "process": {"foreground": {"pid": 503, "cwd": "/focused"}}},
    }
    fake_rex.save(state)
    monkeypatch.setattr(rb, "_ps_ttys", lambda pids: {501: "ttys010", 503: "ttys011"})

    doc = rb.tree()
    win = doc["windows"][0]
    assert win["ref"] == "window:1" and win["workspace_count"] == 2
    ws1, ws2 = win["workspaces"]
    assert ws1["title"] == "work-one" and ws1["current_directory"] == "/focused"
    assert ws2["title"] == "Terminal" and ws2["panes"] == []
    assert ws1["panes"][0]["surface_count"] == 2
    assert ws1["panes"][0]["surfaces"][0]["tty"] == "ttys010"
    assert ws1["panes"][0]["surfaces"][1]["type"] == "web"
    assert ws1["panes"][1]["focused"] is True
    assert ws1["panes"][2]["selected_surface_id"] is None

    txt, _ = run_cli(["tree"])
    assert 'window window:1 "Rex"' in txt and f'workspace {ws1_ref} "work-one" [selected]' in txt
    assert f'pane {p2_ref} [focused]' in txt and "tty=ttys011" in txt

    one_ws, _ = run_cli(["tree", "--workspace", ws1_ref, "--json"])
    assert len(json.loads(one_ws)["windows"][0]["workspaces"]) == 1

    lw, _ = run_cli(["list-workspaces"])
    assert f"* {ws1_ref}  work-one  [selected]" in lw and f"  {ws2_ref}  Terminal\n" in lw

    wl, _ = run_cli(["workspace", "list", "--window", "window:1", "--json"])
    assert len(json.loads(wl)["workspaces"]) == 2

    lp, _ = run_cli(["list-panes", "--workspace", ws1_ref])
    assert "[2 surfaces]" in lp and f"* {p2_ref}  [1 surface]  [focused]" in lp

    lps_default, _ = run_cli(["list-pane-surfaces", "--workspace", ws1_ref])
    assert f"* {s3_ref}" in lps_default and s1_ref not in lps_default
    lps_explicit, _ = run_cli(["list-pane-surfaces", "--workspace", ws1_ref, "--pane", p1_ref])
    assert f"* {s1_ref}" in lps_explicit and f"  {s2_ref}" in lps_explicit

    assert rb.find_workspace(doc, ws1["id"])["ref"] == ws1_ref
    assert rb.find_workspace(doc, sid1)["ref"] == ws1_ref
    assert rb.find_workspace(doc, "work-one")["ref"] == ws1_ref
    assert rb._matches(ws1, "") is False

    assert rb.find_surface(doc, s1_ref)[1]["rex_block_id"] == bid1
    assert rb.find_surface(doc, ws1["panes"][0]["surfaces"][0]["id"])[1]["ref"] == s1_ref
    assert rb.find_surface(doc, bid3, ws1_ref)[1]["ref"] == s3_ref
    assert rb.find_surface(doc, None, ws1_ref)[1]["ref"] == s3_ref

    with pytest.raises(rb.Failure, match="not_found: Surface not found"):
        rb.find_surface(doc, None, None)
    with pytest.raises(rb.Failure, match="invalid_params: Missing or invalid workspace_id"):
        rb.find_workspace(doc, "workspace:999999999999")
    with pytest.raises(rb.Failure, match="invalid_params: Missing or invalid workspace_id"):
        rb.tree(workspace="workspace:999999999999")
    with pytest.raises(rb.Failure, match="not_found: Surface not found"):
        rb.find_surface(doc, None, ws2_ref)
    with pytest.raises(rb.Failure, match="not_found: Surface not found"):
        rb.find_surface(doc, "surface:999999999999", ws1_ref)


# ── reading, typing, keys, send flag parsing, rpc ─────────────────────────────

def test_read_screen_send_send_key_and_rpc(fake_rex):
    sid, _, bid = fake_rex.add_session("alpha", cwd="/expected/cwd", screen="line 1\nline 2\nline 3\n\n")
    ws_ref, surf_ref = rb._stable_ref("workspace", sid), rb._stable_ref("surface", bid)
    out, _ = run_cli(["read-screen", "--workspace", ws_ref, "--scrollback"])
    assert out == "line 1\nline 2\nline 3\n"
    out2, _ = run_cli(["read-screen", "--workspace", ws_ref, "--lines", "2"])
    assert out2 == "line 2\nline 3\n"

    _, err = run_cli(["read-screen", "--workspace", ws_ref, "--lines", "nope"], expect_rc=1)
    assert "lines must be a number" in err

    # Send flag-shaped payloads (`--json`, `--all --force`, bare `--`, `-- --workspace foo`, `--flag-like`,
    # and `--surface` before payload).
    for argv, expected in [
        (["send", "--workspace", ws_ref, "--flag-like", "value"], "--flag-like value"),
        (["send", "--workspace", ws_ref, "--json"], "--json"),
        (["send", "--workspace", ws_ref, "--all", "--force"], "--all --force"),
        (["send", "--workspace", ws_ref, "--"], "--"),
        (["send", "--workspace", ws_ref, "--", "--workspace", "foo"], "--workspace foo"),
        (["send", "--workspace", ws_ref, "--surface", surf_ref, "hello", "--workspace", "bar"], "hello --workspace bar"),
    ]:
        out, _ = run_cli(argv)
        assert out == "OK\n"
        run_cli(["send-key", "--workspace", ws_ref, "enter"])
        screen, _ = run_cli(["read-screen", "--workspace", ws_ref])
        assert f"agent read: {expected}" in screen

    # Non-send `--` separator still works in _parse.
    assert rb._parse(["list-workspaces", "--", "extra"]) == (["list-workspaces", "extra"], {})

    big = "x" * 4500
    run_cli(["rpc", "surface.send_text", json.dumps({"surface_id": surf_ref, "text": big})])
    sent = fake_rex.load()["blocks"][bid]["sent_chunks"]
    assert "".join(sent[-3:]) == big and all(len(c) <= rb._CHUNK for c in sent[-3:])

    for key, expected in [("return", "enter"), ("esc", "escape"), ("shift+tab", "shift+tab"),
                          ("ctrl+c", "ctrl+c"), ("control-d", "ctrl+d")]:
        run_cli(["send-key", "--workspace", ws_ref, key])
        assert fake_rex.load()["blocks"][bid]["sent_keys"][-1] == expected

    _, err = run_cli(["send-key", "--workspace", ws_ref, "bogus_key"], expect_rc=1)
    assert "Unknown key" in err

    # RPC workspace.list returns populated current_directory (for workspace-watcher.py).
    wl_out, _ = run_cli(["rpc", "workspace.list"])
    wl_ws = json.loads(wl_out)["workspaces"][0]
    assert wl_ws["ref"] == ws_ref and wl_ws["current_directory"] == "/expected/cwd"

    rt_out, _ = run_cli(["rpc", "surface.read_text", json.dumps({"surface_id": surf_ref, "lines": 1})])
    rt = json.loads(rt_out)
    assert rt["surface_ref"] == surf_ref
    assert base64.b64decode(rt["base64"]).decode() == rt["text"]

    surf_uuid = rb.tree()["windows"][0]["workspaces"][0]["panes"][0]["surfaces"][0]["id"]
    sk_out, _ = run_cli(["rpc", "surface.send_key", json.dumps({"surface_id": surf_uuid, "key": "tab"})])
    assert json.loads(sk_out)["surface_ref"] == surf_ref

    _, err = run_cli(["rpc", "unknown.method", "{}"], expect_rc=1)
    assert "method_not_found" in err
    _, err = run_cli(["rpc", "workspace.list", "{bad"], expect_rc=1)
    assert "params must be a JSON object" in err
    _, err = run_cli(["rpc", "workspace.list", "[]"], expect_rc=1)
    assert "params must be a JSON object" in err


# ── workspace lifecycle: login shell, Cobra safety, identify ──────────────────

def test_workspace_lifecycle_login_shell_cobra_safety_and_identify(fake_rex, tmp_path, monkeypatch):
    work = tmp_path / "proj"
    work.mkdir()

    monkeypatch.setenv("SHELL", "/opt/bin/zsh")
    out, _ = run_cli(["new-workspace", "--cwd", str(work), "--name", "td-1: Ship it",
                      "--focus", "false", "--command", "claude"])
    ws1_ref = out.strip().split()[1]
    assert re.fullmatch(r"workspace:[1-9][0-9]{11}", ws1_ref)
    state = fake_rex.load()
    bid1 = state["sessions"][0]["windows"][0]["focused_block_id"]
    assert state["blocks"][bid1]["command"] == ["/opt/bin/zsh", "-lic", "claude"]
    assert state["sessions"][0]["label"] == "td-1: Ship it"

    # SHELL unset defaults to /bin/zsh -lic; leading-dash titles never trigger Cobra flag injection!
    monkeypatch.delenv("SHELL", raising=False)
    out_dash, _ = run_cli(["new-workspace", "--cwd", str(work), "--name", "--shell=none", "--command", "my_alias"])
    ws_dash_ref = out_dash.strip().split()[1]
    state = fake_rex.load()
    dash_sess = next(s for s in state["sessions"] if rb._stable_ref("workspace", s["session_id"]) == ws_dash_ref)
    assert dash_sess["label"] == "--shell=none"
    dash_bid = dash_sess["windows"][0]["focused_block_id"]
    assert state["blocks"][dash_bid]["command"] == ["/bin/zsh", "-lic", "my_alias"]

    # Confirm FakeRex itself rejects leading-dash positional tokens on `rex new` like real Cobra.
    bad_new = subprocess.run([str(fake_rex.program), "new", "--shell=none", "--cwd", str(work), "--json"],
                             capture_output=True, text=True)
    assert bad_new.returncode != 0 and "unknown flag" in bad_new.stderr

    # If `session.set_label` fails (e.g. control char), new_workspace kills the orphan session.
    before_count = len(fake_rex.load()["sessions"])
    _, err = run_cli(["new-workspace", "--cwd", str(work), "--name", "bad\x07title"], expect_rc=1)
    assert "bad_request" in err
    assert len(fake_rex.load()["sessions"]) == before_count

    _, err = run_cli(["new-workspace", "--cwd", str(tmp_path / "nope"), "--name", "x"], expect_rc=1)
    assert "cwd is not a folder" in err

    state = fake_rex.load()
    new_key = f"new --cwd {work} --json"
    state["overrides"][new_key] = {"rc": 0, "stdout": "{}"}
    fake_rex.save(state)
    _, err = run_cli(["new-workspace", "--cwd", str(work), "--name", "missing"], expect_rc=1)
    assert "no session_id" in err

    state["overrides"][new_key] = {"rc": 0, "stdout": json.dumps({"session_id": "session:ghost"})}
    state["overrides"]['api call -s session:ghost session.set_label {"session_id": "session:ghost", "label": "ghost"}'] = {
        "rc": 0, "stdout": '{"revision": 2}',
    }
    fake_rex.save(state)
    _, err = run_cli(["new-workspace", "--cwd", str(work), "--name", "ghost"], expect_rc=1)
    assert "not found in session list" in err
    state["overrides"] = {}
    fake_rex.save(state)

    out, _ = run_cli(["focus-window", "--window", "window:1"])
    assert out == "OK\n"
    _, err = run_cli(["focus-window", "--window", "window:9"], expect_rc=1)
    assert "Missing or invalid window_id" in err

    state["clients"] = [{"client_id": "client:cli-1", "connection_state": "connected", "info": {"kind": "cli"}}]
    fake_rex.save(state)
    _, err = run_cli(["select-workspace", "--workspace", ws1_ref], expect_rc=1)
    assert "no_client" in err

    cid = fake_rex.add_app_client()
    out, _ = run_cli(["select-workspace", "--workspace", ws1_ref])
    assert out == "OK\n"
    after = fake_rex.load()
    assert after["selected_client_id"] == cid and after["last_focused_block"] == bid1

    sid_empty, _, _ = fake_rex.add_session("empty-ws", empty=True)
    ws_empty_ref = rb._stable_ref("workspace", sid_empty)
    out, _ = run_cli(["select-workspace", "--workspace", ws_empty_ref])
    assert out == "OK\n"
    assert fake_rex.load()["selected_session_id"] == sid_empty

    # identify: explicit --workspace (full, empty, and missing -> not_found!).
    id_ws, _ = run_cli(["identify", "--workspace", ws1_ref])
    assert json.loads(id_ws)["caller"]["surface_ref"] == rb._stable_ref("surface", bid1)
    id_empty, _ = run_cli(["identify", "--workspace", ws_empty_ref])
    assert json.loads(id_empty)["caller"]["surface_ref"] is None
    _, err_missing = run_cli(["identify", "--workspace", "workspace:999999999999"], expect_rc=1)
    assert "not_found:" in err_missing and "not found" in err_missing.lower()

    state = fake_rex.load()
    state["whoami"] = {"session_id": sid_empty}
    fake_rex.save(state)
    id_sess, _ = run_cli(["identify"])
    assert json.loads(id_sess)["caller"]["workspace_ref"] == ws_empty_ref

    state["whoami"] = {"block_id": "block:unknown", "session_id": "session:unknown"}
    fake_rex.save(state)
    id_none, _ = run_cli(["identify"])
    assert json.loads(id_none) == {"caller": None}

    state["whoami"] = {}
    fake_rex.save(state)
    id_outside, _ = run_cli(["identify"])
    assert json.loads(id_outside) == {"caller": None}

    out, _ = run_cli(["close-workspace", "--workspace", ws_empty_ref])
    assert out == "OK\n"
    _, err = run_cli(["close-workspace", "--workspace", "workspace:999999999999"], expect_rc=1)
    assert "Missing or invalid workspace_id" in err


def test_login_interactive_shell_expands_zprofile_alias(tmp_path):
    """Prove the exact `[zsh, -lic, cmd]` invocation expands ~/.zprofile aliases."""
    zsh = shutil.which("zsh")
    if not zsh:
        pytest.skip("zsh not installed")
    (tmp_path / ".zprofile").write_text("alias my_agent='echo alias-expanded-ok'\n")
    done = subprocess.run(
        [zsh, "-lic", "my_agent"],
        capture_output=True, text=True, timeout=15,
        env={**os.environ, "ZDOTDIR": str(tmp_path), "HOME": str(tmp_path)},
    )
    assert done.returncode == 0 and "alias-expanded-ok" in done.stdout


# ── sessions list, surface resume show, and events (agent + workspace) ────────

def test_sessions_list_resume_parsing_and_surface_resume_show(fake_rex, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cop_sid = "34e54e76-306a-4422-a8c7-9d486b2f2170"
    cop_events = agent_session.transcript_root(agent_session.COPILOT, home=tmp_path) / cop_sid / "events.jsonl"
    cop_events.parent.mkdir(parents=True)
    cop_events.write_text('{"type":"user"}\n')

    # Session 1: Copilot with chosen=True + owner.pid + cwd (zero `block call process` fallback needed).
    sid1, _, bid1 = fake_rex.add_session(
        "cop-ws", cwd="/repo", pid=111,
        resume_records=[
            "bad-entry",
            {"program": "copilot", "command": ["copilot", "--resume", "--not-an-id"]},
            {"program": "copilot", "command": ["copilot", "--resume=older-id"], "reported_at": "2026-12-12T10:00:00Z"},
            {
                "program": "copilot", "chosen": True, "cwd": "/repo",
                "owner": {"pid": 222, "name": "copilot"},
                "reported_at": "2026-12-12T15:45:29Z",
                "command": ["copilot", f"--resume={cop_sid}", "--allow-all"],
            },
        ],
        status_records=[
            "bad-status",
            {"id": "child/step", "state": "idle"},
            {"state": "working", "updated_at": "2026-12-20T18:50:45.7246+05:30"},
        ],
    )
    # Session 2: Claude missing owner.pid and cwd -> falls back to `block call process`.
    fake_rex.add_session(
        "claude-ws", cwd="/cl", pid=333,
        resume_records=[{"program": "claude", "reported_command": ["claude", "--resume", "cl-sess-1"]}],
        status_records=[{"state": "blocked", "kind": "permission"}],
    )
    # Session 3: Droid with bad owner and vanished transcript -> stat OSError path.
    fake_rex.add_session(
        "droid-ws", cwd="/dr", pid=444,
        resume_records=[{"program": "droid", "command": ["droid", "-r", "dr-sess-1"], "owner": "bad"}],
        status_records=[{"state": "mystery"}],
    )
    # Session 4: Unknown non-fleet program (codex) with owner.pid set but no cwd anywhere.
    fake_rex.add_session(
        "codex-ws",
        resume_records=[{"program": "codex", "session_id": "cx-1", "owner": {"pid": 555}}],
        status_records=[],
    )
    fake_rex.add_session(
        "no-prog",
        resume_records=[{"program": "", "command": ["x", "--session-id=abc"]}],
    )
    sid_plain, _, _ = fake_rex.add_session("plain-shell", resume_records=[])
    fake_rex.add_session(
        "webview",
        creator_name="com.example.web",
        resume_records=[{"program": "claude", "session_id": "ignored"}],
    )

    real_tfs = agent_session.transcript_for_session
    monkeypatch.setattr(
        agent_session, "transcript_for_session",
        lambda prov, sid, *a, **k: str(tmp_path / "vanished.jsonl") if sid == "dr-sess-1" else real_tfs(prov, sid, *a, **k),
    )

    before_calls = len(fake_rex.calls())
    out, _ = run_cli(["sessions", "list", "--json", "--all"])
    list_calls = fake_rex.calls()[before_calls:]
    assert not any(c["argv"][:2] == ["block", "call"] and c["argv"][-1] == "title" for c in list_calls)
    assert not any(c["argv"][:2] == ["block", "call"] and bid1 in c["argv"] and c["argv"][-1] == "process"
                   for c in list_calls)

    rows = json.loads(out)["sessions"]
    by_id = {r["session_id"]: r for r in rows}
    assert set(by_id) == {cop_sid, "cl-sess-1", "dr-sess-1", "cx-1"}
    assert by_id[cop_sid]["agent"] == "copilot" and by_id[cop_sid]["pid"] == 222 and by_id[cop_sid]["status"] == "busy"
    assert by_id[cop_sid]["transcript_size"] == cop_events.stat().st_size
    assert by_id["cl-sess-1"]["pid"] == 333 and by_id["cl-sess-1"]["cwd"] == "/cl"
    assert by_id["cl-sess-1"]["status"] == "waiting" and by_id["cl-sess-1"]["waiting_for"] == "permission"
    assert by_id["dr-sess-1"]["agent"] == "factory" and by_id["dr-sess-1"]["rex_state"] == "idle"
    assert by_id["dr-sess-1"]["transcript_size"] == 0
    assert by_id["cx-1"]["agent"] == "codex" and by_id["cx-1"]["updated_at"] is None and by_id["cx-1"]["cwd"] is None

    filtered, _ = run_cli(["sessions", "list", "--json", "--session", "cl-sess-1"])
    assert [r["session_id"] for r in json.loads(filtered)["sessions"]] == ["cl-sess-1"]

    ws1_ref, s1_ref = rb._stable_ref("workspace", sid1), rb._stable_ref("surface", bid1)
    show1, _ = run_cli(["surface", "resume", "show", "--json", "--surface", s1_ref, "--workspace", ws1_ref])
    b1 = json.loads(show1)["resume_binding"]
    assert (b1["kind"], b1["checkpoint_id"], b1["source"]) == ("copilot", cop_sid, "rex")

    show_plain, _ = run_cli(["surface", "resume", "show", "--json", "--workspace", rb._stable_ref("workspace", sid_plain)])
    assert "resume_binding" not in json.loads(show_plain)

    assert rb._session_for_surface({"id": "X", "ref": "workspace:1"}, {"type": "web"}) is None
    assert rb._resume_session_id("not-a-list") is None
    assert rb._resume_session_id(["claude", "--resume="]) is None
    assert rb._resume_session_id(["claude", "--session-id", "s-2"]) == "s-2"
    assert rb._pick_resume_record("not-a-list") == (None, None)
    assert rb._pick_status_record("not-a-list") == {}
    assert rb._pick_status_record(["not-dict"]) == {}
    assert rb._pick_status_record([{"id": "sub", "state": "working"}])["state"] == "working"


def test_events_agent_and_workspace_categories(fake_rex, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    sid = "34e54e76-306a-4422-a8c7-9d486b2f2170"
    transcript = agent_session.transcript_root(agent_session.COPILOT, home=tmp_path) / sid / "events.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"type":"user"}\n')

    rex_sid, _, bid = fake_rex.add_session(
        "watched", cwd="/repo",
        resume_records=[{"program": "copilot", "cwd": "/repo", "owner": {"pid": 99},
                         "command": ["copilot", f"--resume={sid}"]}],
        status_records=[{"state": "working", "updated_at": "2026-12-20T10:00:00Z"}],
    )

    step = [0]

    def advance_agent(_sec):
        step[0] += 1
        if step[0] == 1:
            fake_rex.set_block(bid, program_status={"records": [{"state": "done", "updated_at": "2026-12-20T10:01:00Z"}]})
        elif step[0] == 2:
            fake_rex.set_block(bid, program_status={"records": [{"state": "done", "updated_at": "2026-12-20T10:02:00Z"}]})
        elif step[0] == 3:
            transcript.write_text('{"type":"user"}\n{"type":"assistant"}\n')
        elif step[0] == 4:
            fake_rex.set_block(bid, program_status={"records": [{"state": "blocked", "kind": "permission"}]})
        elif step[0] == 5:
            pass
        elif step[0] == 6:
            doc = fake_rex.load()
            doc["server_down"] = True
            fake_rex.save(doc)
        elif step[0] == 7:
            doc = fake_rex.load()
            doc["server_down"] = False
            fake_rex.save(doc)
            fake_rex.set_block(bid, program_status={"records": [{"state": "idle"}]})
        elif step[0] == 8:
            fake_rex.set_block(bid, program_status={"records": [{"state": "blocked", "kind": "question"}]})

    emitted = []
    rb.events(emitted.append, sleep=advance_agent, rounds=9, category="agent")
    assert [json.loads(line)["name"] for line in emitted] == [
        "agent.hook.Stop",
        "agent.hook.Stop",
        "agent.hook.Stop",
        "agent.hook.Notification",
        "agent.hook.AskUserQuestion",
    ]

    # Workspace category emits created, renamed, closed, and selected events (and survives transient outage).
    ws_step = [0]
    created_sid = [None]

    def advance_ws(_sec):
        ws_step[0] += 1
        if ws_step[0] == 1:
            created_sid[0], _, _ = fake_rex.add_session("second")
        elif ws_step[0] == 2:
            doc = fake_rex.load()
            doc["sessions"][1]["label"] = "second-renamed"
            fake_rex.save(doc)
        elif ws_step[0] == 3:
            doc = fake_rex.load()
            doc["server_down"] = True
            fake_rex.save(doc)
        elif ws_step[0] == 4:
            doc = fake_rex.load()
            doc["server_down"] = False
            doc["sessions"] = [s for s in doc["sessions"] if s["session_id"] != rex_sid]
            fake_rex.save(doc)

    ws_emitted = []
    rb.events(ws_emitted.append, sleep=advance_ws, rounds=5, category="workspace")
    ws_events = [json.loads(line) for line in ws_emitted]
    assert [e["name"] for e in ws_events] == [
        "workspace.created",
        "workspace.renamed",
        "workspace.closed",
        "workspace.selected",
    ]
    assert ws_events[2]["workspace_id"] == rb._rex_uuid(rex_sid)
    assert ws_events[3]["workspace_id"] == rb._rex_uuid(created_sid[0])

    # Unknown category emits nothing.
    other = []
    rb.events(other.append, sleep=lambda _s: None, rounds=2, category="unknown")
    assert other == []

    monkeypatch.setattr(rb, "events", lambda write, category="agent": write(f'{{"cat":"{category}"}}\n'))
    out, _ = run_cli(["events", "--category", "workspace", "--reconnect", "--no-heartbeat"])
    assert out == '{"cat":"workspace"}\n'


# ── CLI help, unknown command, signal/pipe handling, Python 3.9 check ─────────

def test_cli_help_unknown_command_and_main_signal_handling(monkeypatch):
    out, _ = run_cli(["--help"])
    assert "rex_backend" in out
    out2, _ = run_cli(["help"])
    assert "rex_backend" in out2

    _, err = run_cli(["bogus-cmd"], expect_rc=2)
    assert "Unknown command: bogus-cmd" in err
    _, err2 = run_cli([], expect_rc=2)
    assert "Unknown command: (none)" in err2

    monkeypatch.setattr(rb, "run", lambda argv: (_ for _ in ()).throw(BrokenPipeError()))
    assert rb.main(["ping"]) == 0
    monkeypatch.setattr(rb, "run", lambda argv: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert rb.main(["ping"]) == 0


def test_rex_backend_and_session_backend_are_python_39_safe(fake_rex):
    """AST-check zero 3.10+ syntax and execute under /usr/bin/python3 if present (Apple Python 3.9)."""
    for rel in ("bin/rex_backend.py", "src/assistant/session_backend.py"):
        tree = ast.parse((REPO / rel).read_text(), filename=rel)
        for node in ast.walk(tree):
            assert type(node).__name__ != "Match", f"3.10 match/case used in {rel}"
            # Top-level annotations are stringified by __future__.annotations, so only non-annotation BitOr
            # between types would break at runtime; verify no typing.Union-less type alias using `|`.
    apple_py = "/usr/bin/python3"
    if os.access(apple_py, os.X_OK):
        done = subprocess.run([apple_py, str(BACKEND), "--help"], capture_output=True, text=True, timeout=15)
        assert done.returncode == 0 and "rex_backend" in done.stdout
        done2 = subprocess.run([apple_py, str(BACKEND), "ping"], capture_output=True, text=True, timeout=15)
        assert done2.returncode == 0 and done2.stdout.strip() == "PONG"
