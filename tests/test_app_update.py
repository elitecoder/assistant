"""Assistant updates by downloading main from GitHub, with no git, unless
{"self_update": {"download": false}} is in config.json."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import logging
import os
import plistlib
import runpy
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from assistant import failwatch, mode

REPO = Path(__file__).resolve().parent.parent
OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
INSTALL = """#!/usr/bin/env bash
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
printf '%s %s %s\\n' "$here" "${ASSISTANT_SELF_UPDATE:-0}" "$*" >> "$HOME/install-runs"
mkdir -p "$HOME/.claude" && ln -sfn "$here/bin" "$HOME/.claude/bin"
sleep "${FAKE_INSTALL_SLEEP:-0}"
exit "${FAKE_INSTALL_RC:-0}"
"""


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def au(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "self_update", load("self_update", REPO / "bin/self_update.py"))
    mod = load("app_update_mod", REPO / "bin/app_update.py")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "launchctl").write_text(FAKE_LAUNCHCTL)
    (fake_bin / "launchctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    return mod


def turn_on(home: Path, **extra) -> None:
    """On is the default, so this writes only the extra settings."""
    (home / ".assistant").mkdir(exist_ok=True)
    (home / ".assistant/config.json").write_text(json.dumps({"self_update": extra}))


@pytest.fixture
def pulse_loaded(au, tmp_path, monkeypatch):
    """The pulse's LaunchAgent, loaded from `current`. Lists each reload helper started."""
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", f"{current}/bin/run-pulse.py")
    helpers = []
    monkeypatch.setattr(au, "_start_pulse_reload", helpers.append)
    return helpers


def turn_off(home: Path) -> None:
    (home / ".assistant").mkdir(exist_ok=True)
    (home / ".assistant/config.json").write_text(json.dumps({"self_update": {"download": False}}))


def archive(sha: str, files: dict[str, str] | None = None, entries=()) -> bytes:
    """A codeload-style tar.gz: one top folder holding `files`, plus raw `entries`."""
    files = {"install.sh": INSTALL, "bin/ok.py": "x = 1\n", "bin/pulse.py": "", "bin/app_update.py": "",
             "launchagents/com.assistant.assistant-pulse.plist": f"<plist>{sha[:4]}</plist>\n",
             **(files or {})}
    files = {name: text for name, text in files.items() if text is not None}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        top = tarfile.TarInfo(f"assistant-{sha}")
        top.type = tarfile.DIRTYPE
        tar.addfile(top)
        for name, text in files.items():
            info = tarfile.TarInfo(f"assistant-{sha}/{name}")
            data = text.encode()
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
        for info in entries:
            tar.addfile(info, io.BytesIO(b"x" * info.size) if info.isfile() else None)
    return buf.getvalue()


class GitHub:
    """Answers the two URLs app_update asks for, and records each one."""

    def __init__(self, head: str, archives: dict[str, bytes] | None = None):
        self.head, self.archives, self.urls = head, archives or {}, []

    def __call__(self, req, timeout):
        url = req.full_url
        self.urls.append(url)
        if url == "https://api.github.com/repos/elitecoder/assistant/commits/main":
            assert req.get_header("Accept") == "application/vnd.github.sha"
            return io.BytesIO(self.head.encode())
        sha = url.rsplit("/", 1)[1]
        assert url == f"https://codeload.github.com/elitecoder/assistant/tar.gz/{sha}"
        if sha not in self.archives:
            raise OSError("HTTP Error 404: Not Found")
        return io.BytesIO(self.archives[sha])


def runs(home: Path) -> list[str]:
    path = home / "install-runs"
    return path.read_text().splitlines() if path.exists() else []


def set_up(au, home: Path, sha: str = OLD, **extra) -> None:
    """Make the first download by hand."""
    turn_on(home, **extra)
    result = au.maybe_update(now=1000, from_pulse=False, opener=GitHub(sha, {sha: archive(sha)}))
    assert result["changed"] and result["install_rc"] == 0


def test_the_first_download_by_hand_unpacks_main_points_current_at_it_and_installs_from_current(au, tmp_path):
    turn_on(tmp_path)
    result = au.maybe_update(now=1000, from_pulse=False, opener=GitHub(NEW, {NEW: archive(NEW)}))
    app = tmp_path / ".assistant/app"
    assert result["changed"] and result["to_sha"] == NEW[:12] and result["install_rc"] == 0
    assert os.readlink(app / "current") == NEW and (app / NEW / "bin/ok.py").read_text() == "x = 1\n"
    assert not (app / "previous").exists()
    assert runs(tmp_path) == [f"{app}/current 0 --apply"]
    assert os.access(app / NEW / "install.sh", os.X_OK)


def test_the_pulse_running_from_the_checkout_makes_the_first_switch_and_reloads_itself_after_the_run(
        au, tmp_path, monkeypatch, launchctl):
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", "/Users/me/dev/assistant/bin/run-pulse.py")
    agent(tmp_path, "com.assistant.slack-reactor", f"{current}/bin/r.sh", "/Users/me/dev/assistant/bin/r.sh")
    helpers = []
    monkeypatch.setattr(au, "_start_pulse_reload", helpers.append)
    result = au.maybe_update(now=1000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    app = tmp_path / ".assistant/app"
    assert result["changed"] and result["install_rc"] == 0 and "error" not in result
    assert os.readlink(app / "current") == NEW and runs(tmp_path) == [f"{app}/current 1 --apply"]
    assert result["moved_services"] == ["com.assistant.slack-reactor"]
    assert not [c for c in launchctl() if "assistant-pulse" in c and not c.startswith("print")]
    assert helpers == [app] and result["pulse_reload"] == "after this run"


def test_a_pulse_still_loaded_from_elsewhere_after_its_reload_says_so_and_tries_again(au, tmp_path, monkeypatch, launchctl):
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", "/Users/me/dev/assistant/bin/run-pulse.py")
    helpers = []
    monkeypatch.setattr(au, "_start_pulse_reload", helpers.append)
    au.maybe_update(now=1000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    again = au.maybe_update(now=1000 + 3600, opener=GitHub(NEW))
    assert "the pulse still runs from outside current" in again["error"] and len(helpers) == 2
    (tmp_path / "loaded/com.assistant.assistant-pulse").write_text(f"arguments = {{ {current}/bin/run-pulse.py }}\n")
    moved = au.maybe_update(now=1000 + 7200, opener=GitHub(NEW))
    assert "error" not in moved and "pulse_reload" not in moved and len(helpers) == 2
    assert "pulse_reload_ts" not in json.loads((tmp_path / ".assistant/app-update.json").read_text())


def test_a_pulse_whose_launch_agent_changed_is_reloaded_after_the_run(au, tmp_path, monkeypatch, launchctl):
    current = f"{tmp_path}/.assistant/app/current"
    set_up(au, tmp_path)
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", f"{current}/bin/run-pulse.py")
    helpers = []
    monkeypatch.setattr(au, "_start_pulse_reload", helpers.append)
    assert "pulse_reload" not in au.maybe_update(now=5000, opener=GitHub(OLD))
    assert au.maybe_update(now=9000, opener=GitHub(NEW, {NEW: archive(NEW)}))["pulse_reload"] == "after this run"
    assert len(helpers) == 1


def test_a_pulse_that_isnt_loaded_is_never_loaded(au, tmp_path, monkeypatch, launchctl):
    helpers = []
    monkeypatch.setattr(au, "_start_pulse_reload", helpers.append)
    result = au.maybe_update(now=1000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["changed"] and helpers == [] and "pulse_reload" not in result


def test_the_reload_helper_waits_for_the_pulse_run_to_end_then_reloads_it(au, tmp_path, launchctl):
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", "/Users/me/dev/assistant/bin/run-pulse.py")
    assert au.reload_pulse(os.getpid(), wait_sec=0) == f"the pulse run {os.getpid()} didn't end within 0s"
    assert not [c for c in launchctl() if c.startswith(("bootout", "bootstrap"))]
    ended = subprocess.Popen(["true"])
    ended.wait()
    assert au.reload_pulse(ended.pid) is None
    uid = os.getuid()
    assert [c for c in launchctl() if not c.startswith("print")] == [
        f"bootout gui/{uid}/com.assistant.assistant-pulse",
        f"bootstrap gui/{uid} {tmp_path}/Library/LaunchAgents/com.assistant.assistant-pulse.plist"]
    assert current in (tmp_path / "loaded/com.assistant.assistant-pulse").read_text()


def test_the_reload_helper_waits_while_another_pulse_run_is_going(au, tmp_path, launchctl):
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", None)
    (tmp_path / "loaded").mkdir(exist_ok=True)
    (tmp_path / "loaded/com.assistant.assistant-pulse").write_text("\tstate = running\narguments = { /old/bin/run-pulse.py }\n")
    ended = subprocess.Popen(["true"])
    ended.wait()
    assert au.reload_pulse(ended.pid, wait_sec=0) == f"the pulse run {ended.pid} didn't end within 0s"
    assert not [c for c in launchctl() if c.startswith(("bootout", "bootstrap"))]
    (tmp_path / "loaded/com.assistant.assistant-pulse").write_text("\tstate = not running\narguments = { /old/bin/run-pulse.py }\n")
    assert au.reload_pulse(ended.pid, wait_sec=0) is None


def test_a_service_is_started_again_only_once_its_old_copy_is_gone(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agent(tmp_path, "com.assistant.slack-reactor", f"{tmp_path}/.assistant/app/current/bin/r.sh", "/old/bin/r.sh")
    (tmp_path / "fake-bin/launchctl").write_text(FAKE_LAUNCHCTL.replace(
        '  print) [', '  print) if [ -f "$HOME/stopping-$label" ]; then n=$(cat "$HOME/stopping-$label"); '
        'if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$HOME/stopping-$label"; echo "state = running"; exit 0; fi; '
        'rm "$HOME/stopping-$label"; exit 113; fi; [').replace(
        '  bootout) rm', '  bootout) echo 3 > "$HOME/stopping-$label"; rm').replace(
        '  bootstrap) label="$(basename "$3" .plist)";', '  bootstrap) label="$(basename "$3" .plist)"; '
        '[ -f "$HOME/stopping-$label" ] && { echo "Bootstrap failed: 5" >&2; exit 5; };').replace(
        '  load) label="$(basename "$2" .plist)";', '  load) label="$(basename "$2" .plist)"; '
        '[ -f "$HOME/stopping-$label" ] && { echo "Load failed: 5" >&2; exit 5; };'))
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.assistant.slack-reactor"] and "error" not in result
    assert [c.split()[0] for c in launchctl()].count("bootstrap") == 1


def test_the_reload_helper_checks_again_until_the_other_pulse_run_ends(au, tmp_path, monkeypatch, launchctl):
    loaded = tmp_path / "loaded/com.assistant.assistant-pulse"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{tmp_path}/.assistant/app/current/bin/run-pulse.py", "/old/bin/run-pulse.py")
    loaded.write_text("\tstate = running\narguments = { /old/bin/run-pulse.py }\n")
    waits = []
    monkeypatch.setattr(au.time, "sleep", lambda sec: (waits.append(sec), loaded.write_text("\tstate = not running\n")))
    ended = subprocess.Popen(["true"])
    ended.wait()
    assert au.reload_pulse(ended.pid) is None and waits[0] == 1
    assert f"{tmp_path}/.assistant/app/current" in loaded.read_text()


def test_a_process_owned_by_someone_else_counts_as_running(au):
    assert au._alive(1)


def test_a_held_version_with_no_current_link_moves_nothing(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    au.rollback()
    agent(tmp_path, "com.assistant.slack-reactor", f"{tmp_path}/.assistant/app/current/bin/r.sh", "/old/bin/r.sh")
    (tmp_path / ".assistant/app/current").unlink()
    result = au.maybe_update(now=9000, from_pulse=False, opener=GitHub(NEW))
    assert result["skipped_reason"] == "rolled-back" and "moved_services" not in result
    assert not (tmp_path / ".assistant/app/current").exists()


def test_the_reload_command_reports_what_happened(au, tmp_path, launchctl, capsys):
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", "/Users/me/dev/assistant/bin/run-pulse.py")
    ended = subprocess.Popen(["true"])
    ended.wait()
    assert au.main(["--reload-pulse", str(ended.pid)]) == 0
    assert json.loads(capsys.readouterr().out) == {"pulse_reloaded": True, "error": None}
    (tmp_path / "fake-bin/launchctl").write_text(FAKE_LAUNCHCTL.replace(
        'bootstrap) label', 'bootstrap) echo "Bootstrap failed: 5" >&2; exit 5; label').replace(
        'load) label', 'load) echo "Load failed: 5" >&2; exit 5; label'))
    (tmp_path / "loaded/com.assistant.assistant-pulse").unlink()
    assert au.main(["--reload-pulse", str(ended.pid)]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "Load failed: 5"


def test_the_reload_helper_is_started_outside_the_pulse_run(au, tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(au.subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    app = tmp_path / ".assistant/app"
    au._start_pulse_reload(app)
    ((args, kw),) = started
    assert args == [sys.executable, "-I", str(app / "current/bin/app_update.py"), "--reload-pulse", str(os.getpid())]
    assert kw["start_new_session"] and kw["stdin"] == subprocess.DEVNULL
    assert kw["stdout"].name == str(tmp_path / ".assistant/logs/app-update-pulse-reload.log")


def test_a_manual_run_reinstalls_when_the_links_point_elsewhere(au, tmp_path):
    set_up(au, tmp_path)
    link = tmp_path / ".claude/bin"
    link.unlink()
    link.symlink_to(REPO / "bin")
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["installed"] and len(runs(tmp_path)) == 2
    assert link.resolve() == (tmp_path / ".assistant/app/current/bin").resolve()


def test_a_service_restart_that_keeps_failing_is_reported(au, tmp_path):
    set_up(au, tmp_path)
    (tmp_path / ".assistant/service-restart-failed").write_text("com.assistant.x\n")
    result = au.maybe_update(now=5000, opener=GitHub(OLD))
    assert "couldn't restart" in result["error"]


@pytest.mark.parametrize("missing", ["install.sh", "bin/pulse.py", "bin/app_update.py"])
def test_a_commit_missing_a_core_file_is_refused(au, tmp_path, missing):
    set_up(au, tmp_path)
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, {missing: None})}))
    assert result["skipped_reason"] == "syntax-fail" and result["syntax_error"] == f"{missing} is missing"


def test_the_pulse_updates_and_installs_with_the_pulse_flag(au, tmp_path):
    set_up(au, tmp_path)
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    app = tmp_path / ".assistant/app"
    assert result["changed"] and result["from_sha"] == OLD[:12] and result["to_sha"] == NEW[:12]
    assert runs(tmp_path)[-1] == f"{app}/current 1 --apply"
    assert os.readlink(app / "current") == NEW and os.readlink(app / "previous") == OLD


def test_a_new_commit_moves_previous_and_deletes_older_folders(au, tmp_path, pulse_loaded):
    set_up(au, tmp_path)
    app = tmp_path / ".assistant/app"
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    result = au.maybe_update(now=9000, opener=GitHub(NEWER, {NEWER: archive(NEWER)}))
    assert os.readlink(app / "current") == NEWER and os.readlink(app / "previous") == NEW
    assert result["pruned"] == [OLD] and not (app / OLD).exists()
    assert result["from_sha"] == NEW[:12] and result["pulse_reload"] == "after this run"


def test_nothing_is_deleted_while_a_service_restart_is_owed(au, tmp_path):
    set_up(au, tmp_path)
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    (tmp_path / ".assistant/service-restart-failed").write_text("com.assistant.x\n")
    result = au.maybe_update(now=9000, opener=GitHub(NEWER, {NEWER: archive(NEWER)}))
    assert result["changed"] and "pruned" not in result
    assert (tmp_path / ".assistant/app" / OLD).is_dir()


def test_up_to_date_downloads_nothing_and_installs_nothing(au, tmp_path):
    set_up(au, tmp_path, NEW)
    gh = GitHub(NEW, {NEW: archive(NEW)})
    result = au.maybe_update(now=5000, opener=gh)
    assert not result["changed"] and result["skipped_reason"] is None and "error" not in result
    assert gh.urls == ["https://api.github.com/repos/elitecoder/assistant/commits/main"]
    assert len(runs(tmp_path)) == 1


def test_a_failed_install_is_tried_again_next_time(au, tmp_path, monkeypatch):
    set_up(au, tmp_path)
    monkeypatch.setenv("FAKE_INSTALL_RC", "3")
    assert au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))["install_rc"] == 3
    monkeypatch.delenv("FAKE_INSTALL_RC")
    result = au.maybe_update(now=9000, opener=GitHub(NEW))
    assert result["install_rc"] == 0 and "error" not in result
    assert len(runs(tmp_path)) == 3
    au.maybe_update(now=13000, opener=GitHub(NEW))
    assert len(runs(tmp_path)) == 3


def test_a_service_restart_that_failed_is_tried_again_next_time(au, tmp_path):
    set_up(au, tmp_path)
    (tmp_path / ".assistant/service-restart-failed").write_text("com.assistant.x\n")
    result = au.maybe_update(now=5000, opener=GitHub(OLD))
    assert result["installed"] and len(runs(tmp_path)) == 2


def test_an_unchanged_pulse_plist_is_not_reported_as_needing_a_reload(au, tmp_path, pulse_loaded):
    turn_on(tmp_path)
    plist = {"launchagents/com.assistant.assistant-pulse.plist": "<plist/>\n"}
    au.maybe_update(now=1000, from_pulse=False, opener=GitHub(OLD, {OLD: archive(OLD, plist)}))
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, plist)}))
    assert result["changed"] and "pulse_reload" not in result and pulse_loaded == []


@pytest.mark.parametrize("files,problem", [
    ({"bin/pulse.py": "<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> b\n"}, "conflict marker at bin/pulse.py:1"),
    ({"src/assistant/x.py": "def broken(:\n"}, "src/assistant/x.py"),
    ({"install.sh": "<<<<<<< HEAD\n"}, "conflict marker at install.sh:1"),
])
def test_a_broken_commit_is_refused_and_current_stays(au, tmp_path, files, problem):
    set_up(au, tmp_path)
    app = tmp_path / ".assistant/app"
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, files)}))
    assert result["skipped_reason"] == "syntax-fail" and problem in result["syntax_error"]
    assert os.readlink(app / "current") == OLD and not (app / NEW).exists()
    assert len(runs(tmp_path)) == 1


def test_a_refused_commit_is_not_downloaded_again_for_a_day(au, tmp_path):
    set_up(au, tmp_path)
    broken = {NEW: archive(NEW, {"bin/x.py": "def (:\n"})}
    au.maybe_update(now=1000, force=True, opener=GitHub(NEW, broken))
    gh = GitHub(NEW, broken)
    assert au.maybe_update(now=1000 + 3600, opener=gh)["skipped_reason"] == "syntax-fail-known"
    assert len(gh.urls) == 1
    assert au.maybe_update(now=1000 + 86400, opener=gh)["skipped_reason"] == "syntax-fail"
    fixed = au.maybe_update(now=1000 + 90000, opener=GitHub(NEWER, {NEWER: archive(NEWER)}))
    assert fixed["changed"]


def test_a_refusal_holds_only_for_the_python_that_made_it(au, tmp_path, monkeypatch):
    set_up(au, tmp_path)
    broken = {NEW: archive(NEW, {"bin/x.py": "def (:\n"})}
    au.maybe_update(now=1000, force=True, opener=GitHub(NEW, broken))
    monkeypatch.setattr(au.sys, "version_info", (3, 99, 0))
    assert au.maybe_update(now=5000, opener=GitHub(NEW, broken))["skipped_reason"] == "syntax-fail"


def entry(name: str, kind=tarfile.REGTYPE, linkname: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.size, info.linkname = kind, 1 if kind == tarfile.REGTYPE else 0, linkname
    return info


@pytest.mark.parametrize("bad,why", [
    (entry(f"assistant-{NEW}/../escape"), "outside its folder"),
    (entry("/abs"), "top folders"),
    (entry(f"/assistant-{NEW}/x"), "top folders"),
    (entry("other/x"), "top folders"),
    (entry(f"assistant-{NEW}/bin/out", tarfile.SYMTYPE, "../../../outside"), "isn't a plain file or folder"),
    (entry(f"assistant-{NEW}/bin/alias.py", tarfile.SYMTYPE, "ok.py"), "isn't a plain file or folder"),
    (entry(f"assistant-{NEW}/bin/hard", tarfile.LNKTYPE, f"assistant-{NEW}/bin/ok.py"), "isn't a plain file or folder"),
    (entry(f"assistant-{NEW}/bin/fifo", tarfile.FIFOTYPE), "isn't a plain file or folder"),
])
def test_an_archive_with_anything_but_files_and_folders_inside_it_is_refused(au, tmp_path, bad, why):
    set_up(au, tmp_path)
    app = tmp_path / ".assistant/app"
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, entries=[bad])}))
    assert result["skipped_reason"] == "fetch-failed" and why in result["error"]
    assert sorted(p.name for p in app.iterdir()) == [OLD, "current"]
    assert not (tmp_path / ".assistant/escape").exists() and len(runs(tmp_path)) == 1


def test_the_link_escape_the_data_filter_would_catch_is_refused_before_it(au, tmp_path, monkeypatch):
    set_up(au, tmp_path)
    monkeypatch.delattr(au.tarfile, "data_filter", raising=False)
    top = f"assistant-{NEW}"
    chain = [entry(f"{top}/a", tarfile.SYMTYPE, "."), entry(f"{top}/a/a/a/b", tarfile.SYMTYPE, "../../.."),
             entry(f"{top}/b/PWNED")]
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, entries=chain)}))
    assert result["skipped_reason"] == "fetch-failed"
    assert not list(tmp_path.rglob("PWNED"))


def test_a_cut_off_archive_is_a_reported_failure(au, tmp_path):
    set_up(au, tmp_path)
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)[:200]}))
    assert result["skipped_reason"] == "fetch-failed" and result["error"]


@pytest.mark.parametrize("head", ["<html>rate limited</html>", "", "a" * 39])
def test_an_answer_that_isnt_a_commit_id_is_a_fetch_failure(au, tmp_path, head):
    set_up(au, tmp_path)
    result = au.maybe_update(now=5000, opener=GitHub(head))
    assert result["skipped_reason"] == "fetch-failed" and "instead of a commit id" in result["error"]


def test_a_network_failure_is_reported_and_nothing_changes(au, tmp_path):
    set_up(au, tmp_path)
    result = au.maybe_update(now=5000, opener=GitHub(NEW))
    assert result["skipped_reason"] == "fetch-failed" and "404" in result["error"]
    assert os.readlink(tmp_path / ".assistant/app/current") == OLD


def test_a_bad_repo_setting_is_reported_without_a_request(au, tmp_path):
    turn_on(tmp_path, repo="https://evil.example/x")
    gh = GitHub(NEW)
    result = au.maybe_update(now=1000, from_pulse=False, opener=gh)
    assert "owner/name" in result["error"] and gh.urls == []


def test_another_repo_can_be_named(au, tmp_path):
    turn_on(tmp_path, repo="me/fork")
    urls = []

    def opener(req, timeout):
        urls.append(req.full_url)
        raise OSError("offline")
    au.maybe_update(now=1000, from_pulse=False, opener=opener)
    assert urls == ["https://api.github.com/repos/me/fork/commits/main"]


@pytest.mark.parametrize("config", [None, {}, {"self_update": {"download": "false"}},
                                    {"self_update": {"download": 0}}, {"self_update": False}, "not json"])
def test_it_is_on_unless_the_setting_is_false(au, tmp_path, config):
    (tmp_path / ".assistant").mkdir()
    if config is not None:
        (tmp_path / ".assistant/config.json").write_text(config if isinstance(config, str) else json.dumps(config))
    gh = GitHub(NEW, {NEW: archive(NEW)})
    assert au.maybe_update(now=1000, from_pulse=False, opener=gh)["changed"]
    assert gh.urls[0] == "https://api.github.com/repos/elitecoder/assistant/commits/main"
    assert mode.download_updates() is not None


def test_only_download_false_turns_it_off(au, tmp_path):
    turn_off(tmp_path)
    gh = GitHub(NEW, {NEW: archive(NEW)})
    assert au.maybe_update(now=1000, from_pulse=False, opener=gh) is None and gh.urls == []
    assert mode.download_updates() is None


def test_it_waits_an_hour_between_tries_unless_forced(au, tmp_path):
    set_up(au, tmp_path)
    gh = GitHub(NEW, {NEW: archive(NEW)})
    assert au.maybe_update(now=1000 + 3599, opener=gh) is None and gh.urls == []
    assert au.maybe_update(now=1000 + 3599, force=True, opener=gh)["changed"]


def test_three_identical_failures_pause_it_and_force_still_tries(au, tmp_path, monkeypatch):
    monkeypatch.setenv("ASSISTANT_FAILURES_FILE", str(tmp_path / "failures.json"))
    set_up(au, tmp_path)
    for i in range(3):
        result = au.maybe_update(now=2000 + i * 100, interval_sec=0, opener=GitHub(NEW))
        assert result["skipped_reason"] == "fetch-failed"
    gh = GitHub(NEW, {NEW: archive(NEW)})
    assert au.maybe_update(now=2300, interval_sec=0, opener=gh) is None and gh.urls == []
    assert au.maybe_update(now=2300, force=True, opener=gh)["changed"]
    assert not failwatch.backed_off("self-update", now=2301, context="download:elitecoder/assistant")


def test_a_failed_install_is_reported(au, tmp_path, monkeypatch):
    set_up(au, tmp_path)
    monkeypatch.setenv("FAKE_INSTALL_RC", "3")
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["install_rc"] == 3 and result["error"] and "pruned" not in result
    assert os.readlink(tmp_path / ".assistant/app/current") == NEW


def test_a_second_update_while_one_runs_does_nothing(au, tmp_path):
    set_up(au, tmp_path)
    held = au._locked()
    try:
        gh = GitHub(NEW, {NEW: archive(NEW)})
        assert au.maybe_update(now=1000, force=True, opener=gh) is None and gh.urls == []
        assert "another update" in au.rollback()["error"]
    finally:
        held.close()


def test_rollback_swaps_current_and_previous_and_installs(au, tmp_path):
    set_up(au, tmp_path)
    app = tmp_path / ".assistant/app"
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    result = au.rollback()
    assert result == {"rolled_back": True, "from_sha": NEW[:12], "to_sha": OLD[:12], "install_rc": 0}
    assert os.readlink(app / "current") == OLD and os.readlink(app / "previous") == NEW
    assert runs(tmp_path)[-1] == f"{app}/current 0 --apply"


def test_a_rollback_holds_until_main_moves(au, tmp_path):
    set_up(au, tmp_path)
    app = tmp_path / ".assistant/app"
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    au.rollback()
    installs = len(runs(tmp_path))
    gh = GitHub(NEW, {NEW: archive(NEW)})
    result = au.maybe_update(now=9000, opener=gh)
    assert result["skipped_reason"] == "rolled-back" and not result["changed"]
    assert os.readlink(app / "current") == OLD and len(runs(tmp_path)) == installs
    newer = au.maybe_update(now=13000, opener=GitHub(NEWER, {NEWER: archive(NEWER)}))
    assert newer["changed"] and os.readlink(app / "current") == NEWER and "ended_hold" not in newer
    assert "held" not in json.loads((tmp_path / ".assistant/app-update.json").read_text())


def test_rollback_with_no_previous_version_changes_nothing(au, tmp_path):
    set_up(au, tmp_path, NEW)
    assert au.rollback()["rolled_back"] is False
    assert os.readlink(tmp_path / ".assistant/app/current") == NEW


def test_the_command_refuses_to_run_while_the_setting_is_off(au, tmp_path, capsys):
    turn_off(tmp_path)
    assert au.main([]) == 2
    assert '"self_update": {"download": false}' in capsys.readouterr().err


def test_the_command_rolls_back(au, tmp_path, capsys):
    set_up(au, tmp_path)
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert au.main(["--rollback"]) == 0
    assert json.loads(capsys.readouterr().out)["to_sha"] == OLD[:12]


def test_the_command_says_why_nothing_ran(au, tmp_path, capsys):
    set_up(au, tmp_path)
    held = au._locked()
    try:
        assert au.main(["--force"]) == 1
    finally:
        held.close()
    assert "another update is running" in capsys.readouterr().err


def test_the_command_fails_on_a_refused_commit(au, tmp_path, monkeypatch, capsys):
    set_up(au, tmp_path)
    monkeypatch.setattr(au.urllib.request, "urlopen", GitHub(NEW, {NEW: archive(NEW, {"bin/x.py": "def (:\n"})}))
    assert au.main(["--force"]) == 1
    assert json.loads(capsys.readouterr().out)["skipped_reason"] == "syntax-fail"


SHIPPED_LESSONS = (("assistant", "prompts/observer-batch-prompt.md"),
                   ("strategist", "prompts/strategist-draft-prompt.md"),
                   ("assistant-repo", ".claude/rules/assistant-lessons.md"))


def copy_with_lessons(root: Path) -> None:
    """Put the lessons that ship with Assistant under `root`, where a checkout or a copy holds them."""
    for _, rel in SHIPPED_LESSONS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)


def curator_with_stores_in(root: Path, home: Path, monkeypatch):
    """The checkout's lessons tool, reading the shipped Assistant lessons from `root`. No audit or sync runs."""
    curator = load("curator_mod", REPO / "bin/assistant-curator.py")
    monkeypatch.setattr(curator, "_run_lesson_audit_async", lambda: None)
    monkeypatch.setattr(curator, "_sync_to_memory_repo", lambda: None)
    for name, rel in SHIPPED_LESSONS:
        monkeypatch.setitem(curator.TARGETS[name], "path", root / rel)
    monkeypatch.setitem(curator.TARGETS["claude"], "path", home / ".claude/CLAUDE.md")
    return curator


@pytest.fixture
def curator_in_copy(au, tmp_path, monkeypatch):
    """The checkout's lessons tool, with its Assistant stores moved into a
    downloaded copy under this test's home. No audit or sync runs."""
    set_up(au, tmp_path)
    copy = (tmp_path / ".assistant/app" / OLD).resolve()
    return curator_with_stores_in(copy, tmp_path, monkeypatch), copy


@pytest.fixture
def curator_in_checkout(tmp_path, monkeypatch):
    """The lessons tool run from a checkout under this test, outside ~/.assistant/app, holding the shipped
    lessons. No audit or sync runs."""
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / "dev/assistant"
    copy_with_lessons(checkout)
    curator = curator_with_stores_in(checkout, tmp_path, monkeypatch)
    monkeypatch.setattr(curator, "ASSISTANT_REPO", checkout)
    return curator, checkout


@pytest.fixture(params=["curator_in_checkout", "curator_in_copy"], ids=["checkout", "copy"])
def curator_anywhere(request):
    """The lessons tool in a checkout, then in a downloaded copy: it behaves the same in both."""
    curator, root = request.getfixturevalue(request.param)
    copy_with_lessons(root)
    return curator, root


def test_your_assistant_lessons_are_saved_outside_assistants_code(curator_anywhere, tmp_path, monkeypatch, capsys):
    curator, root = curator_anywhere
    before = {p: p.read_text() for p in root.rglob("*.md")}
    assert {root / rel for _, rel in SHIPPED_LESSONS} <= set(before)
    for target, rel in SHIPPED_LESSONS:
        monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "write", "--target", target, "--slug", f"keep-{target}",
                                          "--trigger", "When X", "--rule", f"Do {target} Y."])
        assert curator.main() == 0, target
        saved = tmp_path / f".assistant/saved-lessons/{target}.md"
        assert f"wrote lesson: keep-{target} → {saved}" in capsys.readouterr().out
        text = saved.read_text()
        assert text.startswith(f"# Your {target} lessons\n\nKept outside Assistant's code, so updates keep them. "
                               f"Read after the lessons that ship in {Path(rel).name}.\n\n## Lessons\n\n"), text
        (lesson,) = curator.iter_lessons(text)
        assert (lesson["slug"], lesson["trigger"], lesson["rule"]) == (f"keep-{target}", "When X", f"Do {target} Y.")
    assert {p: p.read_text() for p in root.rglob("*.md")} == before
    for target, rel in SHIPPED_LESSONS:
        monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "list", "--target", target])
        curator.main()
        out = capsys.readouterr().out
        # list names a file only when it holds a lesson, and the Strategist prompt ships none.
        assert (f"[{target}] {root / rel}" in out) == bool(list(curator.iter_lessons((root / rel).read_text())))
        assert f"[{target}] {tmp_path / f'.assistant/saved-lessons/{target}.md'}" in out and f"keep-{target}" in out
    listed_shipped = [t for t, rel in SHIPPED_LESSONS if list(curator.iter_lessons((root / rel).read_text()))]
    assert listed_shipped == ["assistant", "assistant-repo"]


def test_an_assistant_repo_lesson_is_never_staged_in_git(curator_in_checkout, tmp_path, monkeypatch):
    curator, checkout = curator_in_checkout
    ran = []
    monkeypatch.setattr(curator.subprocess, "run",
                        lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "write", "--target", "assistant-repo", "--slug", "mine",
                                      "--rule", "Do Y."])
    assert curator.main() == 0
    assert ran == []
    assert "mine" in (tmp_path / ".assistant/saved-lessons/assistant-repo.md").read_text()


def test_trimming_opens_your_lessons_file(curator_anywhere, tmp_path, monkeypatch):
    curator, _ = curator_anywhere
    opened = []
    monkeypatch.setattr(curator.os, "execvp", lambda editor, argv: opened.append(argv))
    monkeypatch.setenv("EDITOR", "true")
    for target, _ in SHIPPED_LESSONS:
        monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "trim", "--target", target])
        curator.main()
    assert opened == [["true", str(tmp_path / f".assistant/saved-lessons/{target}.md")] for target, _ in SHIPPED_LESSONS]


def test_your_lesson_cant_reuse_a_shipped_lessons_name(curator_anywhere, tmp_path, monkeypatch):
    curator, root = curator_anywhere
    shipped = next(curator.iter_lessons((root / "prompts/observer-batch-prompt.md").read_text()))["slug"]
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "write", "--target", "assistant", "--slug", shipped,
                                      "--rule", "Do Y."])
    assert curator.main() == 2
    assert not (tmp_path / ".assistant/saved-lessons/assistant.md").exists()


def test_your_lessons_name_cant_be_reused(curator_anywhere, tmp_path, monkeypatch):
    curator, root = curator_anywhere
    argv = ["assistant-curator.py", "write", "--target", "assistant", "--slug", "mine", "--rule", "Do Y."]
    monkeypatch.setattr(sys, "argv", argv)
    assert curator.main() == 0
    assert curator.main() == 2
    assert [L["slug"] for L in curator.iter_lessons((tmp_path / ".assistant/saved-lessons/assistant.md").read_text())] == ["mine"]


def test_the_audit_finds_a_misfiled_lesson_of_yours(curator_anywhere, tmp_path):
    curator, root = curator_anywhere
    saved = tmp_path / ".assistant/saved-lessons/assistant.md"
    saved.parent.mkdir(parents=True)
    saved.write_text("## Lessons\n\n<!-- lesson: squirrel-thing, scope: squirrel, added: 2026-01-01 -->\nDo Z.\n")
    assert [(m["slug"], m["current_target"], m["suggested_target"], m["shipped_in"])
            for m in curator.find_misrouted()] == [("squirrel-thing", "assistant", "ffp", None)]


def test_the_audit_says_a_misfiled_shipped_lesson_changes_through_a_pull_request(
        curator_anywhere, tmp_path, monkeypatch, capsys):
    curator, root = curator_anywhere
    # The copy's fixture runs the checkout's tool on the copy's files, which sit outside its folder.
    named = (lambda rel: Path(rel)) if curator.ASSISTANT_REPO == root else (lambda rel: root / rel)
    prompt = root / "prompts/observer-batch-prompt.md"
    prompt.write_text(prompt.read_text().replace(
        "## Lessons\n", "## Lessons\n\n<!-- lesson: shipped-squirrel, scope: squirrel, added: 2026-01-01 -->\n"
                        "Ship Z.\n", 1))
    saved = tmp_path / ".assistant/saved-lessons/assistant.md"
    saved.parent.mkdir(parents=True)
    saved.write_text("## Lessons\n\n<!-- lesson: mine-squirrel, scope: squirrel, added: 2026-01-01 -->\nDo Z.\n")
    assert [(m["slug"], m["current_target"], m["suggested_target"], m["shipped_in"])
            for m in curator.find_misrouted()] == [
        ("shipped-squirrel", "assistant", "ffp", named("prompts/observer-batch-prompt.md")),
        ("mine-squirrel", "assistant", "ffp", None)]
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "audit"])
    assert curator.main() == 0
    out = capsys.readouterr().out
    assert ("      → it ships with Assistant, so remove it through a pull request to "
            f"{named('prompts/observer-batch-prompt.md')}\n") in out
    assert "rm shipped-squirrel" not in out
    assert "      → assistant-curator.py rm mine-squirrel --target assistant\n" in out


def test_your_lesson_can_be_removed_but_a_shipped_one_cant(curator_anywhere, tmp_path, monkeypatch, capsys):
    curator, root = curator_anywhere
    # The checkout's tool sits in the checkout; the copy's fixture runs the checkout's tool on the copy's
    # files, which sit outside its folder, so the message names them in full.
    named = (lambda rel: rel) if curator.ASSISTANT_REPO == root else (lambda rel: root / rel)
    shipped = {rel: (root / rel).read_text() for _, rel in SHIPPED_LESSONS}
    refused = []
    for target, rel in SHIPPED_LESSONS:
        # The Strategist prompt ships no lesson, so there's none of its own to refuse.
        for lesson in list(curator.iter_lessons(shipped[rel]))[:1]:
            slug = lesson["slug"]
            for scoped in (["--target", target], []):
                monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "rm", slug, *scoped])
                assert curator.main() == 2, (target, scoped)
                assert capsys.readouterr().err == (
                    f"ERROR: lesson {slug!r} ships with Assistant, so the lessons tool can't remove it. "
                    f"Change it through a pull request to {named(rel)}.\n")
            refused.append(target)
    assert refused == ["assistant", "assistant-repo"]
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "write", "--target", "assistant", "--slug", "mine",
                                      "--rule", "Do Y."])
    assert curator.main() == 0
    mine = tmp_path / ".assistant/saved-lessons/assistant.md"
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "rm", "mine"])
    assert curator.main() == 0
    assert "removed lesson: mine (from assistant)" in capsys.readouterr().out
    assert list(curator.iter_lessons(mine.read_text())) == []
    # A lesson of yours whose name a later version also ships: rm removes yours and leaves the shipped one.
    both = next(curator.iter_lessons(shipped["prompts/observer-batch-prompt.md"]))["slug"]
    mine.write_text(mine.read_text() + f"\n<!-- lesson: {both}, scope: general, added: 2026-01-01 -->\nMine.\n")
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "rm", both, "--target", "assistant"])
    assert curator.main() == 0
    assert list(curator.iter_lessons(mine.read_text())) == []
    assert {rel: (root / rel).read_text() for _, rel in SHIPPED_LESSONS} == shipped


def test_the_slack_session_finds_the_lessons_tool_next_to_itself():
    import comms_lib
    assert comms_lib.Paths.from_env({"HOME": "/nowhere"}).curator == REPO / "bin/assistant-curator.py"


def test_a_download_left_by_an_interrupted_run_is_used_without_downloading_again(au, tmp_path):
    set_up(au, tmp_path)
    au.download("elitecoder/assistant", NEW, tmp_path / ".assistant/app", GitHub(NEW, {NEW: archive(NEW)}))
    gh = GitHub(NEW)
    result = au.maybe_update(now=5000, opener=gh)
    assert result["changed"] and result["install_rc"] == 0
    assert gh.urls == ["https://api.github.com/repos/elitecoder/assistant/commits/main"]


# --- the pulse picks the updater from the setting


@pytest.fixture
def pulse(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OBSERVER_AUDIT", "0")
    (tmp_path / ".assistant").mkdir()
    return load("pulse_download_mod", REPO / "bin/pulse.py")


def fake(name: str, result: dict, calls: list):
    mod = type(sys)(name)

    def maybe_update(*args, **kwargs):
        calls.append((name, args))
        return result
    mod.maybe_update = maybe_update
    return mod


def ledger(home: Path) -> list[dict]:
    path = home / ".assistant/actions-ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_with_the_setting_on_the_pulse_downloads_and_never_runs_the_git_updater(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    calls = []
    done = {"attempted": True, "changed": True, "installed": True, "install_rc": 0,
            "skipped_reason": None, "source": "download", "from_sha": OLD[:12], "to_sha": NEW[:12]}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", done, calls))
    monkeypatch.setitem(sys.modules, "self_update", fake("self_update", {}, calls))
    pulse.self_update_pulse(7)
    assert calls == [("app_update", ())]
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert row["evidence"] == f"downloaded {OLD[:12]}..{NEW[:12]}; install=ran"


def test_the_ledger_says_when_the_pulse_restarts_onto_the_new_version(pulse, tmp_path, monkeypatch):
    done = {"attempted": True, "changed": True, "installed": True, "install_rc": 0, "skipped_reason": None,
            "source": "download", "from_sha": "", "to_sha": NEW[:12], "pulse_reload": "after this run"}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", done, []))
    pulse.self_update_pulse(7)
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert row["outcome"] == "verified"
    assert row["evidence"] == f"downloaded first version..{NEW[:12]}; install=ran; the pulse restarts onto it after this run"


def test_a_refused_download_says_a_newer_main_replaces_it(pulse, tmp_path, monkeypatch):
    refused = {"attempted": True, "changed": False, "installed": False, "skipped_reason": "syntax-fail",
               "source": "download", "from_sha": OLD[:12], "to_sha": NEW[:12], "syntax_error": "bin/app_update.py is missing"}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", refused, []))
    pulse.self_update_pulse(7)
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update-syntax-fail"]
    assert row["evidence"] == (f"refused self-update {OLD[:12]}..{NEW[:12]} (a newer main replaces it): "
                               "bin/app_update.py is missing")


def test_with_the_setting_off_the_pulse_uses_the_git_updater(pulse, tmp_path, monkeypatch):
    turn_off(tmp_path)
    calls = []
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", {}, calls))
    monkeypatch.setitem(sys.modules, "self_update", fake("self_update", None, calls))
    pulse.self_update_pulse(7)
    assert calls == [("self_update", (pulse.REPO,))]


def test_a_first_download_is_named_in_the_ledger(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    first = {"attempted": True, "changed": True, "installed": True, "install_rc": 0,
             "skipped_reason": None, "source": "download", "from_sha": "", "to_sha": NEW[:12]}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", first, []))
    pulse.self_update_pulse(7)
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert row["evidence"].startswith(f"downloaded first version..{NEW[:12]}")


def test_an_install_that_hangs_is_stopped_and_reported(au, tmp_path, monkeypatch):
    set_up(au, tmp_path)
    monkeypatch.setattr(au, "INSTALL_TIMEOUT_SEC", 1)
    monkeypatch.setenv("FAKE_INSTALL_SLEEP", "5")
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["install_rc"] == -1 and "timed out after 1s" in result["error"]


def test_a_pulse_plist_the_old_version_lacked_counts_as_changed(au, tmp_path, pulse_loaded):
    turn_on(tmp_path)
    au.maybe_update(now=1000, from_pulse=False,
                    opener=GitHub(OLD, {OLD: archive(OLD, {"launchagents/com.assistant.assistant-pulse.plist": None})}))
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["pulse_reload"] == "after this run" and len(pulse_loaded) == 1


def test_each_attempt_and_each_pause_is_logged(au, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ASSISTANT_FAILURES_FILE", str(tmp_path / "failures.json"))
    set_up(au, tmp_path)
    log = logging.getLogger("app_update_test")
    with caplog.at_level(logging.INFO, logger="app_update_test"):
        for i in range(4):
            au.maybe_update(now=2000 + i, interval_sec=0, opener=GitHub(NEW), log=log)
    messages = [r.getMessage() for r in caplog.records]
    assert sum('"skipped_reason": "fetch-failed"' in m for m in messages) == 3
    assert messages[-1] == "self-update: paused after repeating the same failure"


def test_the_command_updates_now(au, tmp_path, monkeypatch, capsys):
    set_up(au, tmp_path)
    monkeypatch.setattr(au.urllib.request, "urlopen", GitHub(NEW, {NEW: archive(NEW)}))
    assert au.main(["--force"]) == 0
    assert json.loads(capsys.readouterr().out)["to_sha"] == NEW[:12]
    monkeypatch.setattr(au.urllib.request, "urlopen", GitHub(NEWER))
    assert au.main(["--force"]) == 1


def test_running_the_file_runs_the_command(au, tmp_path, monkeypatch, capsys):
    turn_off(tmp_path)
    monkeypatch.setattr(sys, "argv", ["app_update.py"])
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(REPO / "bin/app_update.py"), run_name="__main__")
    assert stop.value.code == 2
    assert '"download": false' in capsys.readouterr().err


FAKE_LAUNCHCTL = """#!/bin/bash
echo "$*" >> "$HOME/launchctl-calls"
label="${2##*/}"
case "$1" in
  print) [ -f "$HOME/loaded/$label" ] || exit 113; cat "$HOME/loaded/$label" ;;
  bootout) rm -f "$HOME/loaded/$label" ;;
  bootstrap) label="$(basename "$3" .plist)"; echo "arguments = { $HOME/.assistant/app/current/bin/x }" > "$HOME/loaded/$label" ;;
  load) label="$(basename "$2" .plist)"; echo "arguments = { $HOME/.assistant/app/current/bin/x }" > "$HOME/loaded/$label" ;;
esac
"""


def agent(home: Path, label: str, program: str, loaded_from: str | None) -> None:
    agents = home / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": ["/usr/bin/python3", program]}))
    if loaded_from:
        (home / "loaded").mkdir(exist_ok=True)
        (home / "loaded" / label).write_text(f"arguments = {{ {loaded_from} }}\n")


@pytest.fixture
def launchctl(au, tmp_path):
    return lambda: (tmp_path / "launchctl-calls").read_text().splitlines() if (tmp_path / "launchctl-calls").exists() else []


def test_a_manual_run_moves_services_still_loaded_from_the_checkout(au, tmp_path, launchctl):
    current = f"{tmp_path}/.assistant/app/current"
    agent(tmp_path, "com.assistant.slack-reactor", f"{current}/bin/spawn-slack-reactor.sh", "/Users/me/dev/assistant/bin/x")
    agent(tmp_path, "com.assistant.comms", f"{current}/bin/comms.py", f"{current}/bin/comms.py")
    agent(tmp_path, "com.assistant.unloaded", f"{current}/bin/u.py", None)
    agent(tmp_path, "com.assistant.elsewhere", "/Users/me/dev/assistant/bin/e.py", "/Users/me/dev/assistant/bin/e.py")
    set_up(au, tmp_path)
    uid = os.getuid()
    calls = launchctl()
    assert f"bootout gui/{uid}/com.assistant.slack-reactor" in calls
    assert f"bootstrap gui/{uid} {tmp_path}/Library/LaunchAgents/com.assistant.slack-reactor.plist" in calls
    assert not any("bootout" in c and ("comms" in c or "unloaded" in c or "elsewhere" in c) for c in calls)
    assert not any("elsewhere" in c for c in calls)


def test_the_pulse_moves_other_services_but_never_reloads_itself_or_the_daemon(au, tmp_path, monkeypatch, launchctl):
    set_up(au, tmp_path)
    current = f"{tmp_path}/.assistant/app/current"
    monkeypatch.setattr(au, "_start_pulse_reload", lambda root: None)
    agent(tmp_path, "com.assistant.slack-reactor", f"{current}/bin/r.sh", "/old/bin/r.sh")
    agent(tmp_path, "com.assistant.assistant-pulse", f"{current}/bin/run-pulse.py", "/old/bin/run-pulse.py")
    agent(tmp_path, "com.mukul.assistant-daemon", f"{current}/bin/daemon.py", "/old/bin/daemon.py")
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["moved_services"] == ["com.assistant.slack-reactor"]
    reloads = [c for c in launchctl() if c.startswith(("bootout", "bootstrap", "load"))]
    assert reloads and all("slack-reactor" in c for c in reloads)


def test_a_manual_run_when_up_to_date_still_moves_services(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agent(tmp_path, "com.assistant.slack-reactor", f"{tmp_path}/.assistant/app/current/bin/r.sh", "/old/bin/r.sh")
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.assistant.slack-reactor"]


def test_a_service_that_wont_start_is_named_with_the_reason(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agent(tmp_path, "com.assistant.slack-reactor", f"{tmp_path}/.assistant/app/current/bin/r.sh", "/old/bin/r.sh")
    (tmp_path / "fake-bin/launchctl").write_text(FAKE_LAUNCHCTL.replace(
        'bootstrap) label', 'bootstrap) echo "Bootstrap failed: 5" >&2; exit 5; label').replace(
        'load) label', 'load) echo "Load failed: 5" >&2; exit 5; label'))
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.assistant.slack-reactor (couldn't start: Load failed: 5)"]
    assert result["error"] == "couldn't start com.assistant.slack-reactor (couldn't start: Load failed: 5)"
    assert [c.split()[0] for c in launchctl()].count("bootstrap") >= 2


def test_a_service_that_bootstrap_refuses_is_loaded_instead(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agent(tmp_path, "com.assistant.slack-reactor", f"{tmp_path}/.assistant/app/current/bin/r.sh", "/old/bin/r.sh")
    (tmp_path / "fake-bin/launchctl").write_text(FAKE_LAUNCHCTL.replace(
        'bootstrap) label', 'bootstrap) echo "Bootstrap failed: 5" >&2; exit 5; label'))
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.assistant.slack-reactor"] and "error" not in result
    assert f"load {tmp_path}/Library/LaunchAgents/com.assistant.slack-reactor.plist" in launchctl()


def test_an_unreadable_launch_agent_is_left_alone(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    (tmp_path / "Library/LaunchAgents").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Library/LaunchAgents/com.assistant.broken.plist").write_text("not a plist")
    assert au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))["moved_services"] == []


@pytest.mark.parametrize("on,status", [(True, "PASS"), (False, "FAIL")])
def test_the_setup_check_needs_git_only_for_git_updates(au, tmp_path, monkeypatch, on, status):
    if not on:
        turn_off(tmp_path)
    doctor = load("doctor_mod", REPO / "bin/assistant-doctor.py")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    check = doctor.check_git()
    assert check.status == getattr(doctor, status) and check.core


def test_with_the_setting_off_a_downloaded_copy_never_runs_the_git_updater(pulse, tmp_path, monkeypatch):
    turn_off(tmp_path)
    calls = []
    monkeypatch.setitem(sys.modules, "self_update", fake("self_update", None, calls))
    monkeypatch.setattr(pulse, "REPO", tmp_path / ".assistant/app" / NEW)
    pulse.self_update_pulse(7)
    pulse.self_update_pulse(8)
    assert calls == []
    rows = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert len(rows) == 1 and "run install.sh --apply from your checkout" in rows[0]["evidence"]


def test_the_off_note_comes_back_after_a_day(pulse, tmp_path):
    assert pulse._download_off_result(now=1000)["skipped_reason"] == "download-off"
    assert pulse._download_off_result(now=1000 + 86399) is None
    assert pulse._download_off_result(now=1000 + 86400)["skipped_reason"] == "download-off"


def test_a_held_rollback_is_quiet_in_the_ledger(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    held = {"attempted": True, "changed": False, "installed": False, "skipped_reason": "rolled-back",
            "source": "download", "from_sha": OLD[:12], "to_sha": NEW[:12]}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", held, []))
    pulse.self_update_pulse(7)
    assert [r for r in ledger(tmp_path) if r["kind"].startswith("self-update")] == []



def test_the_git_update_is_still_described_as_a_pull(pulse, tmp_path, monkeypatch):
    turn_off(tmp_path)
    pulled = {"attempted": True, "changed": True, "installed": False, "skipped_reason": None,
              "from_sha": OLD[:12], "to_sha": NEW[:12], "files_changed": ["bin/x.py", "docs/y.md"]}
    monkeypatch.setitem(sys.modules, "self_update", fake("self_update", pulled, []))
    pulse.self_update_pulse(7)
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert row["evidence"] == f"pulled {OLD[:12]}..{NEW[:12]} (2 file(s)); install=not-needed"


def test_an_archive_of_only_absolute_paths_is_refused(au, tmp_path):
    set_up(au, tmp_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in ("/pwned.txt", "/x/y.txt"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: buf.getvalue()}))
    assert result["skipped_reason"] == "fetch-failed" and "not one named folder" in result["error"]
    assert not list(tmp_path.rglob("pwned.txt"))


def test_the_services_with_the_older_names_are_moved_too(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agent(tmp_path, "com.mukul.assistant-cmux-watcher", f"{tmp_path}/.assistant/app/current/bin/cmux-watcher.py",
          "/Users/me/dev/assistant/bin/cmux-watcher.py")
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.mukul.assistant-cmux-watcher"]


def test_a_running_daemon_stops_every_update(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    (tmp_path / "loaded").mkdir(exist_ok=True)
    (tmp_path / "loaded/com.mukul.assistant-daemon").write_text("\tstate = running\n")
    gh = GitHub(NEW, {NEW: archive(NEW)})
    for from_pulse in (True, False):
        result = au.maybe_update(now=5000, force=True, from_pulse=from_pulse, opener=gh)
        assert result["skipped_reason"] == "daemon-running"
        assert "launchctl disable" in result["error"] and "bootout" in result["error"]
    assert gh.urls == [] and os.readlink(tmp_path / ".assistant/app/current") == OLD


def test_a_daemon_that_is_loaded_but_not_running_doesnt_stop_updates(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    (tmp_path / "loaded").mkdir(exist_ok=True)
    (tmp_path / "loaded/com.mukul.assistant-daemon").write_text("\tstate = not running\n")
    assert au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))["changed"]


def test_only_a_forced_manual_run_ends_a_rollback_hold_and_says_so(au, tmp_path):
    set_up(au, tmp_path)
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    au.rollback()
    kept = au.maybe_update(now=9000, from_pulse=False, opener=GitHub(NEW))
    assert kept["skipped_reason"] == "rolled-back" and os.readlink(tmp_path / ".assistant/app/current") == OLD
    result = au.maybe_update(now=9000, force=True, from_pulse=False, opener=GitHub(NEW))
    assert result["changed"] and result["ended_hold"] == NEW[:12]
    assert os.readlink(tmp_path / ".assistant/app/current") == NEW
    assert "held" not in json.loads((tmp_path / ".assistant/app-update.json").read_text())


def test_a_commit_whose_updater_wont_start_is_refused(au, tmp_path):
    set_up(au, tmp_path)
    broken = archive(NEW, {"bin/app_update.py": "import no_such_module_for_this_test\n"})
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: broken}))
    assert result["skipped_reason"] == "syntax-fail" and "won't start" in result["syntax_error"]
    assert "no_such_module_for_this_test" in result["syntax_error"]
    assert os.readlink(tmp_path / ".assistant/app/current") == OLD


def test_the_real_updater_starts_from_a_copy_of_this_tree(au, tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(REPO, copy, ignore=shutil.ignore_patterns(".git", ".venv", ".worktrees", "__pycache__", "node_modules"))
    assert au.starts(copy) == (True, "ok")


def test_an_update_whose_restart_failed_is_a_failed_ledger_row(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    done = {"attempted": True, "changed": True, "installed": True, "install_rc": 0, "skipped_reason": None,
            "source": "download", "from_sha": OLD[:12], "to_sha": NEW[:12],
            "error": "install.sh couldn't restart a running service; the next run tries again"}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", done, []))
    pulse.self_update_pulse(7)
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert row["outcome"] == "failed" and "couldn't restart" in row["evidence"]


def test_the_lessons_tool_still_opens_a_checkout_store_for_trimming(au, tmp_path, monkeypatch):
    curator = load("curator_trim_checkout", REPO / "bin/assistant-curator.py")
    monkeypatch.setitem(curator.TARGETS["claude"], "path", tmp_path / ".claude/CLAUDE.md")
    opened = []
    monkeypatch.setattr(curator.os, "execvp", lambda editor, argv: opened.append(argv))
    monkeypatch.setenv("EDITOR", "true")
    monkeypatch.setattr(sys, "argv", ["assistant-curator.py", "trim", "--target", "claude"])
    curator.main()
    assert opened == [["true", str(tmp_path / ".claude/CLAUDE.md")]]


def test_the_manual_first_run_from_the_checkout_is_not_refused(au, tmp_path):
    turn_on(tmp_path)
    result = au.maybe_update(now=1000, from_pulse=False, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["changed"] and result["install_rc"] == 0


def test_a_manual_install_has_no_time_limit(au, tmp_path, monkeypatch):
    turn_on(tmp_path)
    monkeypatch.setattr(au, "INSTALL_TIMEOUT_SEC", 1)
    monkeypatch.setenv("FAKE_INSTALL_SLEEP", "2")
    result = au.maybe_update(now=1000, from_pulse=False, opener=GitHub(NEW, {NEW: archive(NEW)}))
    assert result["install_rc"] == 0 and "error" not in result


def test_rollback_with_no_current_version_says_so(au, tmp_path):
    set_up(au, tmp_path)
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    (tmp_path / ".assistant/app/current").unlink()
    assert au.rollback()["rolled_back"] is False


def test_an_updater_that_crashes_is_a_failed_ledger_row_once_an_hour(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    broken = type(sys)("app_update")

    def crash(**_):
        raise ImportError("no module named self_update")
    broken.maybe_update = crash
    monkeypatch.setitem(sys.modules, "app_update", broken)
    pulse.self_update_pulse(7)
    pulse.self_update_pulse(8)
    rows = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert len(rows) == 1 and rows[0]["outcome"] == "failed"
    assert "the updater stopped with ImportError: no module named self_update" in rows[0]["evidence"]


def test_download_updates_clear_the_git_updaters_dirty_clock(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    marker = tmp_path / ".assistant/self-update.json"
    marker.write_text(json.dumps({"last_attempt_ts": 5, "dirty_since_ts": 1}))
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", None, []))
    pulse.self_update_pulse(7)
    assert json.loads(marker.read_text()) == {"last_attempt_ts": 5}


@pytest.mark.parametrize("config", [None, "{not json"])
def test_with_no_setting_or_an_unreadable_config_the_pulse_downloads(pulse, tmp_path, monkeypatch, config):
    if config:
        (tmp_path / ".assistant/config.json").write_text(config)
    calls = []
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", None, calls))
    monkeypatch.setitem(sys.modules, "self_update", fake("self_update", None, calls))
    monkeypatch.setattr(pulse, "REPO", tmp_path / ".assistant/app" / NEW)
    pulse.self_update_pulse(7)
    assert calls == [("app_update", ())]
    assert [r for r in ledger(tmp_path) if r["kind"].startswith("self-update")] == []


def test_a_launch_agent_with_a_comment_xml_parsers_reject_is_still_moved(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    current = f"{tmp_path}/.assistant/app/current"
    agents = tmp_path / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    text = (REPO / "launchagents/com.assistant.connector-outlook.plist").read_text()
    assert "--" in text.split("<!--", 1)[1].split("-->", 1)[0], "the real file still has the comment this test is about"
    (agents / "com.assistant.connector-outlook.plist").write_text(text.replace("__REPO__", current))
    (tmp_path / "loaded").mkdir(exist_ok=True)
    (tmp_path / "loaded/com.assistant.connector-outlook").write_text("arguments = { /Users/me/dev/assistant/bin/x }\n")
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.assistant.connector-outlook"]


def test_a_load_that_exits_zero_but_starts_nothing_fails_the_run(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agent(tmp_path, "com.assistant.slack-reactor", f"{tmp_path}/.assistant/app/current/bin/r.sh", "/old/bin/r.sh")
    (tmp_path / "fake-bin/launchctl").write_text(FAKE_LAUNCHCTL.replace(
        'bootstrap) label', 'bootstrap) echo "Bootstrap failed: 5" >&2; exit 5; label').replace(
        'load) label', 'load) exit 0; label'))
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == ["com.assistant.slack-reactor (couldn't start: it isn't loaded from current afterwards)"]
    assert result["error"]


def test_a_dirty_clock_that_cant_be_cleared_never_stops_the_update(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    marker = tmp_path / ".assistant/self-update.json"
    marker.write_text(json.dumps({"dirty_since_ts": 1}))
    calls = []
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", None, calls))
    (tmp_path / ".assistant").chmod(0o500)
    try:
        pulse.self_update_pulse(7)
    finally:
        (tmp_path / ".assistant").chmod(0o700)
    assert calls == [("app_update", ())]


def test_a_commit_whose_updater_hangs_on_start_is_refused(au, tmp_path, monkeypatch):
    set_up(au, tmp_path)
    monkeypatch.setattr(au, "START_TIMEOUT_SEC", 1)
    hung = archive(NEW, {"bin/app_update.py": "import time\ntime.sleep(30)\n"})
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: hung}))
    assert result["skipped_reason"] == "syntax-fail" and result["syntax_error"] == "bin/app_update.py --help didn't finish in 1s"


def test_a_launch_agent_that_cant_be_read_is_left_alone(au, tmp_path, launchctl):
    set_up(au, tmp_path)
    agents = tmp_path / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "com.assistant.gone.plist").symlink_to(tmp_path / "nowhere.plist")
    result = au.maybe_update(now=5000, from_pulse=False, opener=GitHub(OLD))
    assert result["moved_services"] == [] and "error" not in result


def test_a_git_marker_with_no_dirty_clock_is_left_as_it_is(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    marker = tmp_path / ".assistant/self-update.json"
    marker.write_text('{"last_attempt_ts": 5}')
    os.utime(marker, (100, 100))
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", None, []))
    pulse.self_update_pulse(7)
    assert marker.read_text() == '{"last_attempt_ts": 5}' and marker.stat().st_mtime == 100


# --- edits and lessons survive updates


def edited_copy(au, home: Path, files: dict[str, str]) -> Path:
    """The first download by hand of OLD holding `files`; returns `current`."""
    turn_on(home)
    result = au.maybe_update(now=1000, from_pulse=False, opener=GitHub(OLD, {OLD: archive(OLD, files)}))
    assert result["changed"] and result["install_rc"] == 0
    return home / ".assistant/app/current"


def test_the_download_records_what_it_unpacked(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    recorded = json.loads((current / au.MANIFEST).read_text())
    assert recorded["docs/guide.md"] == hashlib.sha256(b"guide\n").hexdigest()
    assert set(recorded) == {"install.sh", "bin/ok.py", "bin/pulse.py", "bin/app_update.py",
                             "launchagents/com.assistant.assistant-pulse.plist", "docs/guide.md"}


def test_edits_and_added_files_in_current_move_to_each_new_version(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n", "skills/lesson/SKILL.md": "skill\n"})
    (current / "docs/guide.md").write_text("my guide\n")
    (current / "skills/lesson/notes.md").write_text("my notes\n")
    for generated in ("bin/__pycache__/ok.cpython-313.pyc", "slack-reactor/package-lock.json",
                      "slack-reactor/node_modules/x/index.js", "docs/.DS_Store", "docs/.guide.md.swp"):
        (current / generated).parent.mkdir(parents=True, exist_ok=True)
        (current / generated).write_text("generated\n")
    upstream = {"docs/guide.md": "guide\n", "skills/lesson/SKILL.md": "skill v2\n"}
    first = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, upstream)}))
    assert first["changed"] and "error" not in first
    assert first["carried_edits"] == ["docs/guide.md", "skills/lesson/notes.md"]
    second = au.maybe_update(now=9000, opener=GitHub(NEWER, {NEWER: archive(NEWER, upstream)}))
    assert second["changed"] and second["carried_edits"] == ["docs/guide.md", "skills/lesson/notes.md"]
    assert os.readlink(current) == NEWER
    assert (current / "docs/guide.md").read_text() == "my guide\n"
    assert (current / "skills/lesson/notes.md").read_text() == "my notes\n"
    assert (current / "skills/lesson/SKILL.md").read_text() == "skill v2\n"
    for generated in ("bin/__pycache__", "slack-reactor", "docs/.DS_Store", "docs/.guide.md.swp"):
        assert not (current / generated).exists(), generated


def test_an_edit_to_a_file_main_also_changed_holds_the_update_and_copies_nothing(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    (current / "docs/guide.md").write_text("my guide\n")
    (current / "docs/mine.md").write_text("mine\n")
    gh = GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide v2\n"})})
    held = au.maybe_update(now=5000, opener=gh)
    assert not held["changed"] and held["skipped_reason"] == "local-edits"
    assert held["error"].startswith("your edits to docs/guide.md in ~/.assistant/app/current conflict with "
                                    f"changes in main {NEW[:12]}")
    assert os.readlink(current) == OLD and (current / "docs/guide.md").read_text() == "my guide\n"
    new = tmp_path / ".assistant/app" / NEW
    assert (new / "docs/guide.md").read_text() == "guide v2\n" and not (new / "docs/mine.md").exists()
    assert runs(tmp_path) == [f"{tmp_path}/.assistant/app/current 0 --apply"]
    (current / "docs/guide.md").unlink()
    moved = au.maybe_update(now=9000, opener=gh)
    assert moved["changed"] and moved["carried_edits"] == ["docs/mine.md"]
    assert (current / "docs/guide.md").read_text() == "guide v2\n"


def test_an_edit_main_made_too_is_not_a_conflict(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    (current / "docs/guide.md").write_text("guide v2\n")
    result = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide v2\n"})}))
    assert result["changed"] and "carried_edits" not in result and "error" not in result


def test_a_folder_unpacked_before_downloads_were_recorded_gets_the_record_from_its_commit(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    (current / au.MANIFEST).unlink()
    (current / "docs/guide.md").write_text("my guide\n")
    gone = au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide\n"})}))
    assert gone["skipped_reason"] == "fetch-failed" and os.readlink(current) == OLD
    assert gone["error"].startswith(f"could not download {OLD[:12]} to find your edits: ")
    gh = GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide\n"}),
                      OLD: archive(OLD, {"docs/guide.md": "guide\n"})})
    result = au.maybe_update(now=9000, opener=gh)
    assert result["changed"] and result["carried_edits"] == ["docs/guide.md"]
    assert f"https://codeload.github.com/elitecoder/assistant/tar.gz/{OLD}" in gh.urls
    assert (current / "docs/guide.md").read_text() == "my guide\n"
    assert sorted(p.name for p in (tmp_path / ".assistant/app").iterdir()) == [OLD, NEW, "current", "previous"]


def test_a_rollback_keeps_edits_made_in_current(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide\n"})}))
    (current / "docs/guide.md").write_text("my guide\n")
    result = au.rollback()
    assert result["rolled_back"] and result["carried_edits"] == ["docs/guide.md"]
    assert os.readlink(current) == OLD and (current / "docs/guide.md").read_text() == "my guide\n"


def test_a_rollback_after_editing_a_file_twice_keeps_the_newest_edit(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    (current / "docs/guide.md").write_text("first edit\n")
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide\n"})}))
    (current / "docs/guide.md").write_text("second edit\n")
    result = au.rollback()
    assert result["rolled_back"] and result["carried_edits"] == ["docs/guide.md"]
    assert os.readlink(current) == OLD and (current / "docs/guide.md").read_text() == "second edit\n"


def test_going_back_to_a_held_version_keeps_the_newest_edit(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    gh = GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide\n"})})
    au.maybe_update(now=5000, opener=gh)
    (current / "docs/guide.md").write_text("first edit\n")
    assert au.rollback()["rolled_back"]
    (current / "docs/guide.md").write_text("second edit\n")
    result = au.maybe_update(now=9000, force=True, from_pulse=False, opener=gh)
    assert result["changed"] and result["ended_hold"] == NEW[:12] and result["carried_edits"] == ["docs/guide.md"]
    assert os.readlink(current) == NEW and (current / "docs/guide.md").read_text() == "second edit\n"


def test_a_rollback_that_would_drop_an_edit_is_refused(au, tmp_path):
    current = edited_copy(au, tmp_path, {"docs/guide.md": "guide\n"})
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, {"docs/guide.md": "guide v2\n"})}))
    (current / "docs/guide.md").write_text("my guide\n")
    result = au.rollback()
    assert result == {"rolled_back": False, "error": au._edits_conflict(["docs/guide.md"], f"previous {OLD[:12]}")}
    assert os.readlink(current) == NEW and (current / "docs/guide.md").read_text() == "my guide\n"
    assert (tmp_path / ".assistant/app" / OLD / "docs/guide.md").read_text() == "guide\n"


def test_a_rollback_that_cant_tell_edits_apart_is_refused(au, tmp_path, monkeypatch):
    current = edited_copy(au, tmp_path, {})
    au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW)}))
    (current / au.MANIFEST).unlink()
    monkeypatch.setattr(au.urllib.request, "urlopen", GitHub(NEW))
    result = au.rollback()
    assert not result["rolled_back"] and result["error"].startswith(f"could not download {NEW[:12]} to find your edits: ")
    assert os.readlink(current) == NEW


def test_the_ledger_names_the_edits_an_update_kept(pulse, tmp_path, monkeypatch):
    turn_on(tmp_path)
    done = {"attempted": True, "changed": True, "installed": True, "install_rc": 0, "skipped_reason": None,
            "source": "download", "from_sha": OLD[:12], "to_sha": NEW[:12], "carried_edits": ["docs/guide.md"]}
    monkeypatch.setitem(sys.modules, "app_update", fake("app_update", done, []))
    pulse.self_update_pulse(7)
    (row,) = [r for r in ledger(tmp_path) if r["kind"] == "self-update"]
    assert row["evidence"] == f"downloaded {OLD[:12]}..{NEW[:12]}; install=ran; kept your edits to docs/guide.md"


def test_saved_lessons_join_the_end_of_the_prompts_lessons(tmp_path, monkeypatch):
    from assistant import local_lessons
    monkeypatch.setenv("HOME", str(tmp_path))
    prompt = "# P\n\n## Lessons\n\n<!-- lesson: a, scope: general, added: 2026-01-01 -->\nA.\n\n## After\n\nZ\n"
    assert local_lessons.path("assistant") == tmp_path / ".assistant/saved-lessons/assistant.md"
    assert local_lessons.blocks("assistant") == ""
    assert local_lessons.added_to(prompt, "assistant") == prompt
    saved = tmp_path / ".assistant/saved-lessons/assistant.md"
    saved.parent.mkdir(parents=True)
    saved.write_text("# Saved\n\n## Lessons\n\nBlurb.\n")
    assert local_lessons.blocks("assistant") == ""
    assert local_lessons.added_to(prompt, "assistant") == prompt
    saved.write_text("# Saved\n\n## Lessons\n\nBlurb.\n\n<!-- lesson: b, scope: general, added: 2026-01-02 -->\nB.\n\n")
    assert local_lessons.blocks("assistant") == "<!-- lesson: b, scope: general, added: 2026-01-02 -->\nB.\n"
    assert local_lessons.added_to(prompt, "assistant") == (
        "# P\n\n## Lessons\n\n<!-- lesson: a, scope: general, added: 2026-01-01 -->\nA.\n\n"
        "<!-- lesson: b, scope: general, added: 2026-01-02 -->\nB.\n\n## After\n\nZ\n")
    assert local_lessons.added_to("# P\n", "assistant") == (
        "# P\n\n## Lessons\n\n<!-- lesson: b, scope: general, added: 2026-01-02 -->\nB.\n")
    assert local_lessons.added_to(prompt, "strategist") == prompt


def observer_prompt(home: Path, prompt_file: Path) -> str:
    """The prompt the Observer is given, read back from its run folder."""
    pulse = load("pulse_observer_mod", REPO / "bin/pulse.py")
    pulse.OBSERVER_BATCH_PROMPT = prompt_file
    import llm_runner

    class Stop(Exception):
        pass

    def stop(*a, **k):
        raise Stop
    original = llm_runner.load_route_config
    llm_runner.load_route_config = stop
    try:
        with pytest.raises(Stop):
            pulse.call_observer_batch([{"ws_ref": "workspace:1", "title": "t", "cwd": str(home)}], pulse_idx=1, batch_idx=0)
    finally:
        llm_runner.load_route_config = original
    return (home / ".assistant/observer-runs/0001/batch-0/prompt.md").read_text()


def test_a_lesson_saved_in_a_downloaded_copy_reaches_the_observer_after_two_updates(au, tmp_path, monkeypatch):
    shipped = {rel: (REPO / rel).read_text() for rel in (
        "bin/assistant-curator.py", "src/assistant/__init__.py", "src/assistant/local_lessons.py",
        "prompts/observer-batch-prompt.md", "prompts/strategist-draft-prompt.md", ".claude/rules/assistant-lessons.md")}
    current = edited_copy(au, tmp_path, shipped)
    env = {**os.environ, "HOME": str(tmp_path)}
    write = subprocess.run([sys.executable, str(current / "bin/assistant-curator.py"), "write", "--target", "assistant",
                            "--slug", "kept-lesson", "--trigger", "When the Observer judges X",
                            "--rule", "Say Y."], env=env, capture_output=True, text=True)
    assert write.returncode == 0, write.stderr
    assert "kept-lesson" not in (current / "prompts/observer-batch-prompt.md").read_text()
    assert "<!-- lesson: kept-lesson, " in (tmp_path / ".assistant/saved-lessons/assistant.md").read_text()
    newer = {**shipped, "prompts/observer-batch-prompt.md": shipped["prompts/observer-batch-prompt.md"] + "\nUpstream rule.\n"}
    assert au.maybe_update(now=5000, opener=GitHub(NEW, {NEW: archive(NEW, shipped)}))["changed"]
    result = au.maybe_update(now=9000, opener=GitHub(NEWER, {NEWER: archive(NEWER, newer)}))
    assert result["changed"] and "carried_edits" not in result and "error" not in result
    assert sorted(p.name for p in (tmp_path / ".assistant/app").iterdir()) == [NEW, NEWER, "current", "previous"]
    listed = subprocess.run([sys.executable, str(current / "bin/assistant-curator.py"), "list", "--target", "assistant"],
                            env=env, capture_output=True, text=True)
    assert "kept-lesson" in listed.stdout
    prompt = observer_prompt(tmp_path, current / "prompts/observer-batch-prompt.md")
    lessons = prompt[prompt.index("\n## Lessons\n"):prompt.index("\n\n---\n\n## RUNTIME CONTEXT\n")]
    assert "Upstream rule." in lessons
    assert "<!-- lesson: kept-lesson, scope: general, added: " in lessons
    assert lessons.rstrip().endswith("**When the Observer judges X**\n\nSay Y.")


def test_a_saved_strategist_lesson_reaches_the_strategist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved = tmp_path / ".assistant/saved-lessons/strategist.md"
    saved.parent.mkdir(parents=True)
    saved.write_text("## Lessons\n\n<!-- lesson: draft-well, scope: general, added: 2026-01-02 -->\nDraft well.\n")
    strategist = load("strategist_lessons_mod", REPO / "bin/strategist.py")
    prompts = []
    monkeypatch.setattr(strategist, "_spawn", lambda prompt, run_dir, name: prompts.append(prompt))
    monkeypatch.setattr(strategist, "read_draft", lambda path: None)
    monkeypatch.setattr(strategist, "read_context_file", lambda path: None)
    strategist.call_strategist_draft({"id": "g"}, "research", "T", "D", 1)
    strategist.call_strategist_context({"id": "d"}, 1)
    for prompt in prompts:
        lessons = prompt[prompt.index("\n## Lessons\n"):prompt.index("\n\n---\n\n## RUNTIME CONTEXT")]
        assert lessons.rstrip().endswith("<!-- lesson: draft-well, scope: general, added: 2026-01-02 -->\nDraft well.")
    assert len(prompts) == 2
