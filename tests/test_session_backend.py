"""assistant.session_backend picks the program sessions are kept in: cmux (default) or Rex.

Covers:
  * the choice itself (`mode.session_backend`, `session_backend.backend`, `session_backend.cli`)
    in both Default and Pro mode, plus `ASSISTANT_SESSION_BACKEND` env override;
  * every script that names a cmux path: with cmux (default), with Rex chosen (in both
    Default and Pro mode), and when `assistant.session_backend` can't be loaded;
  * `cmux_sessions` (`cli_path`, `session_cli`, `in_rex`) and `comms_lib.Paths.from_env()`;
  * a source gate that fails when a file runs cmux without asking `session_backend`.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

import cmux_sessions
import comms_lib
from assistant import mode, session_backend

REPO = Path(__file__).resolve().parent.parent
APP = "/Applications/cmux.app/Contents/Resources/bin/cmux"
FAKE = str(REPO / "tests" / "no-real-cmux-in-tests")  # what conftest points CMUX_BIN at
ON_PATH = "/found/on/path/cmux"
REX_CLI = str(REPO / "bin" / "rex_backend.py")

# (script under bin/, the constant holding cmux's path, value with CMUX_BIN set, value without)
SCRIPTS = (
    ("pulse.py", "CMUX_BIN", FAKE, APP),
    ("cmux-watcher.py", "CMUX_BIN", FAKE, APP),
    ("purge-stale-awaiting.py", "CMUX_BIN", FAKE, APP),
    ("merge-pr-dispatch.py", "CMUX", FAKE, APP),
    ("cmux-send.py", "CMUX", FAKE, APP),
    ("build-ws-context.py", "CMUX_BIN", FAKE, APP),
    ("tools/workspace-peek.py", "CMUX", FAKE, APP),
    ("todo-server.py", "CMUX_BIN", ON_PATH, ON_PATH),        # these three never read CMUX_BIN
    ("workspace-watcher.py", "CMUX_BIN", ON_PATH, ON_PATH),
    ("world-scanner.py", "CMUX_BIN", ON_PATH, ON_PATH),
    ("pick-ws-batch.py", "CMUX", APP, APP),                  # these two name the app outright
    ("pick-open-todos.py", "CMUX", APP, APP),
    ("render-assistant-page.py", "CMUX_CLI", "cmux", "cmux"),  # these three run `cmux` from PATH
    ("tools/write-receipt.py", "CMUX_CLI", "cmux", "cmux"),
    ("tools/memory_seeds.py", "CMUX_CLI", "cmux", "cmux"),
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ASSISTANT_SESSION_BACKEND", raising=False)
    (tmp_path / ".assistant").mkdir()
    return tmp_path


def configure(home: Path, **config) -> None:
    (home / ".assistant" / "config.json").write_text(json.dumps(config))


def load(filename: str):
    name = "session_backend_test_" + re.sub(r"\W", "_", filename)
    spec = importlib.util.spec_from_file_location(name, REPO / "bin" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[name]
    return module


# ── the choice ────────────────────────────────────────────────────────────────

@pytest.mark.real_mode
@pytest.mark.parametrize("config", [
    {},
    {"mode": "default"},
    {"mode": "pro"},
    {"mode": "default", "sessions": {"backend": "cmux"}},
    {"mode": "pro", "sessions": {"backend": "cmux"}},
])
def test_default_without_rex_setting_stays_on_cmux(home, config):
    configure(home, **config)
    assert session_backend.backend() == "cmux"
    assert session_backend.cli("/any/cmux") == "/any/cmux"


@pytest.mark.real_mode
@pytest.mark.parametrize("config", [
    {"sessions": {"backend": "rex"}},
    {"mode": "default", "sessions": {"backend": "rex"}},
    {"mode": "pro", "sessions": {"backend": "rex"}},
])
def test_rex_config_selects_rex_in_both_default_and_pro_modes(home, config):
    configure(home, **config)
    assert mode.session_backend() == "rex"
    assert session_backend.backend() == "rex"
    assert session_backend.cli("/any/cmux") == REX_CLI


@pytest.mark.real_mode
def test_env_override_takes_precedence_and_ignores_invalid_values(home, monkeypatch):
    configure(home, mode="pro", sessions={"backend": "cmux"})
    monkeypatch.setenv("ASSISTANT_SESSION_BACKEND", "  REX ")
    assert session_backend.backend() == "rex"
    assert session_backend.cli("/any/cmux") == REX_CLI

    configure(home, mode="pro", sessions={"backend": "rex"})
    monkeypatch.setenv("ASSISTANT_SESSION_BACKEND", "cmux")
    assert session_backend.backend() == "cmux"
    assert session_backend.cli("/any/cmux") == "/any/cmux"

    # Invalid env override falls through to config.json.
    monkeypatch.setenv("ASSISTANT_SESSION_BACKEND", "screen")
    assert session_backend.backend() == "rex"


@pytest.mark.real_mode
@pytest.mark.parametrize("sessions", ["rex", ["rex"], {"backend": "screen"}, {"backend": True},
                                      {"backend": ["rex"]}, {}, None])
def test_a_setting_that_is_not_exactly_cmux_or_rex_is_no_setting(home, sessions):
    configure(home, mode="pro", sessions=sessions)
    assert mode.session_backend() is None
    assert session_backend.backend() == "cmux"


@pytest.mark.real_mode
def test_an_unreadable_config_is_cmux(home):
    (home / ".assistant" / "config.json").write_text('{"sessions": {"backend": "rex"}')
    assert mode.session_backend() is None
    assert session_backend.backend() == "cmux"


def test_a_failure_while_asking_is_cmux_and_never_stops_the_script(home, monkeypatch):
    configure(home, sessions={"backend": "rex"})
    assert session_backend.cli("/any/cmux") == REX_CLI

    def broken():
        raise RuntimeError("config cannot be read")

    monkeypatch.setattr(mode, "session_backend", broken)
    assert session_backend.backend() == "cmux"
    assert session_backend.cli("/any/cmux") == "/any/cmux"


# ── every script that names a cmux path ───────────────────────────────────────

@pytest.fixture
def cmux_on_path(monkeypatch):
    import shutil
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: ON_PATH if name == "cmux" else real(name, *a, **k))


@pytest.mark.real_mode
@pytest.mark.parametrize("config", [
    {"mode": "default"},
    {"mode": "pro"},
    {"mode": "pro", "sessions": {"backend": "cmux"}},
], ids=["default mode", "pro mode", "pro mode, cmux chosen"])
@pytest.mark.parametrize("filename, constant, with_cmux_bin, without", SCRIPTS, ids=[row[0] for row in SCRIPTS])
def test_without_rex_each_script_runs_the_cmux_it_always_ran(home, monkeypatch, cmux_on_path, config,
                                                             filename, constant, with_cmux_bin, without):
    configure(home, **config)
    assert getattr(load(filename), constant) == with_cmux_bin
    monkeypatch.delenv("CMUX_BIN")
    assert getattr(load(filename), constant) == without


@pytest.mark.real_mode
@pytest.mark.parametrize("config", [
    {"mode": "default", "sessions": {"backend": "rex"}},
    {"mode": "pro", "sessions": {"backend": "rex"}},
], ids=["default mode, rex", "pro mode, rex"])
@pytest.mark.parametrize("filename, constant", [row[:2] for row in SCRIPTS], ids=[row[0] for row in SCRIPTS])
def test_with_rex_chosen_each_script_runs_the_rex_backend(home, cmux_on_path, config, filename, constant):
    configure(home, **config)
    assert getattr(load(filename), constant) == REX_CLI


@pytest.mark.real_mode
@pytest.mark.parametrize("filename, constant, with_cmux_bin, without", SCRIPTS, ids=[row[0] for row in SCRIPTS])
def test_a_script_runs_cmux_when_session_backend_cannot_be_loaded(home, monkeypatch, cmux_on_path,
                                                                  filename, constant, with_cmux_bin, without):
    configure(home, mode="pro", sessions={"backend": "rex"})
    monkeypatch.setitem(sys.modules, "assistant.session_backend", None)
    monkeypatch.delattr("assistant.session_backend", raising=False)
    assert getattr(load(filename), constant) == with_cmux_bin
    monkeypatch.delenv("CMUX_BIN")
    assert getattr(load(filename), constant) == without


def test_the_session_reader_runs_cmux_when_session_backend_cannot_be_loaded(home, monkeypatch):
    configure(home, sessions={"backend": "rex"})
    assert cmux_sessions.cli_path() == REX_CLI
    assert cmux_sessions.in_rex() is True
    monkeypatch.setitem(sys.modules, "assistant.session_backend", None)
    monkeypatch.delattr("assistant.session_backend", raising=False)
    reloaded = load("cmux_sessions.py")
    assert reloaded._session_backend is None and reloaded.in_rex() is False
    assert reloaded.cli_path() == FAKE and reloaded.session_cli("/any/cmux") == "/any/cmux"


@pytest.mark.real_mode
def test_the_comms_daemon_and_the_session_reader_follow_the_same_choice(home, monkeypatch, cmux_on_path, tmp_path):
    configure(home, mode="default")
    assert str(comms_lib.Paths.from_env().cmux_bin) == FAKE
    assert str(comms_lib.Paths.from_env({"HOME": str(home)}).cmux_bin) == APP
    assert cmux_sessions.cli_path() == FAKE
    monkeypatch.delenv("CMUX_BIN")
    bundled = tmp_path / "bundled-cmux"
    bundled.write_text("#!/bin/sh\n")
    monkeypatch.setenv("CMUX_BUNDLED_CLI_PATH", str(bundled))
    assert cmux_sessions.cli_path() == ON_PATH  # not executable, so not used
    bundled.chmod(0o755)
    assert cmux_sessions.cli_path() == str(bundled)
    assert cmux_sessions.in_rex() is False

    configure(home, mode="default", sessions={"backend": "rex"})
    assert str(comms_lib.Paths.from_env().cmux_bin) == REX_CLI
    assert cmux_sessions.cli_path() == REX_CLI and cmux_sessions.in_rex() is True


def test_no_file_runs_cmux_without_asking_which_program_holds_the_sessions():
    """Every script that works out cmux's path must pass it through session_backend.cli()."""
    cmux_only = {
        "bin/cmux-ws-numberer.py",
        "bin/cmux-restore-sessions.py",
        "hooks/cmux-auto-resume.py",
        "bin/agent_session.py",
        "src/assistant/session_backend.py",
        "bin/rex_backend.py",
    }
    names_cmux = re.compile(r"cmux\.app/Contents|which\(\"cmux\"\)|\"CMUX_BIN\"|or \"cmux\"|= \"cmux\"$", re.M)
    asks = re.compile(r"session_backend\.(cli|backend)\(|session_cli\(")
    bare = re.compile(r"\[\s*[\"']cmux[\"']\s*,")
    unasked = []
    for folder in ("bin", "src", "hooks", "work_queue"):
        for path in sorted((REPO / folder).rglob("*.py")):
            relative = path.relative_to(REPO).as_posix()
            text = path.read_text()
            if relative in cmux_only:
                continue
            if bare.search(text) or (names_cmux.search(text) and not asks.search(text)):
                unasked.append(relative)
    assert unasked == []
