#!/usr/bin/env python3
"""app_update — keep Assistant current by downloading main from GitHub.

On unless ~/.assistant/config.json has {"self_update": {"download": false}}.
While it's off, the pulse uses bin/self_update.py, which updates with git.

Assistant runs from ~/.assistant/app/current, a link to
~/.assistant/app/<commit>/. Your checkout is never read or written, and no git
runs. Once an hour, the pulse:

  1. Asks the GitHub API for the newest commit on main.
  2. If it's new, downloads that commit's archive from codeload.github.com and
     unpacks it to ~/.assistant/app/<commit>/.
  3. Checks the unpacked files: no conflict markers, and every Python file
     parses. A commit that fails is refused and stays refused, with a reminder
     once a day, until main moves.
  4. Copies files you changed or added in `current`, such as edits through
     ~/.claude/skills or the operating guide, into the new folder. If main
     changed one of those files too, it stays on the old version until you
     move your edit.
  5. Points `current` at the new folder in one step, points `previous` at the
     old one, and runs install.sh --apply from `current`.
  6. Reloads each Assistant service still loaded from elsewhere. The pulse
     can't reload itself, so a helper reloads it once this pulse run ends.
  7. Deletes every other downloaded folder.

The first pulse after this turns on, running from your checkout, makes the
first download and moves every service, itself included, onto `current`.

Run it by hand:
  app_update.py --force     update now, ignoring the hourly limit; ends a rollback hold
  app_update.py --rollback  point `current` back at `previous`
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import self_update  # noqa: E402
from assistant import mode  # noqa: E402

DEFAULT_REPO = "elitecoder/assistant"
BRANCH = "main"
DEFAULT_INTERVAL_SEC = 3600
REJECT_REMIND_SEC = 86400
INSTALL_TIMEOUT_SEC = 300
NET_TIMEOUT_SEC = 60
START_TIMEOUT_SEC = 60
SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[\w.-]+/[\w.-]+")
SELF_PLIST = f"launchagents/{self_update.SELF_PLIST_LABEL}.plist"
REQUIRED_FILES = ("install.sh", "bin/pulse.py", "bin/app_update.py")
DAEMON_LABEL = "com.mukul.assistant-daemon"
PULSE_LABEL = self_update.SELF_PLIST_LABEL
PULSE_WAIT_SEC = 3600
GONE_WAIT_SEC = 10
MANIFEST = ".download-manifest.json"
GENERATED_DIRS = {"__pycache__", "node_modules", ".venv-mem0"}
GENERATED_FILES = {".DS_Store", "slack-reactor/package-lock.json"}


def app_root() -> Path:
    return Path(os.environ["HOME"]) / ".assistant" / "app"


def marker_path() -> Path:
    return Path(os.environ["HOME"]) / ".assistant" / "app-update.json"


def _locked():
    """An open, exclusively locked file, or None when another update holds it."""
    path = marker_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def settings() -> dict | None:
    return mode.download_updates()


def repo_slug(block: dict) -> str:
    slug = block.get("repo", DEFAULT_REPO)
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        raise ValueError(f"self_update.repo must look like owner/name, not {slug!r}")
    return slug


def _get(url: str, accept: str, opener=None):
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "assistant-self-update"})
    return (opener or urllib.request.urlopen)(req, timeout=NET_TIMEOUT_SEC)


def latest_sha(slug: str, opener=None) -> str:
    with _get(f"https://api.github.com/repos/{slug}/commits/{BRANCH}",
              "application/vnd.github.sha", opener) as resp:
        sha = resp.read(100).decode("ascii", "replace").strip()
    if not SHA.fullmatch(sha):
        raise ValueError(f"GitHub returned {sha[:60]!r} instead of a commit id")
    return sha


def _checked_members(tar: tarfile.TarFile) -> tuple[str, list[tarfile.TarInfo]]:
    """The archive's one top folder and its members. Refuses `..`, more than
    one top folder, and anything but plain files and folders: the repo holds
    no links, and a link could point outside the folder."""
    members = tar.getmembers()
    tops = {m.name.split("/", 1)[0] for m in members}
    if len(tops) != 1 or not next(iter(tops)):
        raise ValueError(f"the archive has {len(tops)} top folders, not one named folder")
    for m in members:
        if m.name.startswith("/") or ".." in Path(m.name).parts:
            raise ValueError(f"the archive entry {m.name!r} points outside its folder")
        if not (m.isfile() or m.isdir()):
            raise ValueError(f"the archive entry {m.name!r} isn't a plain file or folder")
    return tops.pop(), members


def download(slug: str, sha: str, root: Path, opener=None) -> Path:
    """Unpack `sha` to root/<sha> and return that folder. A folder already
    there is complete, because it's only renamed into place once unpacked."""
    dest = root / sha
    if dest.is_dir():
        return dest
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".incoming-", dir=root) as tmp:
        archive = Path(tmp) / "archive.tar.gz"
        with _get(f"https://codeload.github.com/{slug}/tar.gz/{sha}", "application/gzip", opener) as resp, \
                archive.open("wb") as out:
            shutil.copyfileobj(resp, out)
        with tarfile.open(archive, "r:gz") as tar:
            top, members = _checked_members(tar)
            extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
            tar.extractall(tmp, members=members, **extra)
        (Path(tmp) / top / MANIFEST).write_text(json.dumps(files(Path(tmp) / top), sort_keys=True))
        os.replace(Path(tmp) / top, dest)
    return dest


def files(tree: Path) -> dict[str, str]:
    """The SHA-256 of each file under `tree`, by its path, leaving out what
    running Assistant generates there."""
    out = {}
    for folder, dirs, names in os.walk(tree):
        dirs[:] = [d for d in dirs if d not in GENERATED_DIRS]
        for name in names:
            path = Path(folder) / name
            rel = path.relative_to(tree).as_posix()
            if rel == MANIFEST or rel in GENERATED_FILES or name in GENERATED_FILES \
                    or path.suffix in (".pyc", ".pyo", ".swp") or path.is_symlink():
                continue
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def manifest(slug: str, sha: str, root: Path, opener=None) -> dict[str, str]:
    """What root/<sha> held when it was unpacked. A folder unpacked before
    this was recorded gets it from a fresh download of the same commit."""
    path = root / sha / MANIFEST
    if not path.is_file():
        with tempfile.TemporaryDirectory(prefix=".incoming-", dir=root) as tmp:
            shutil.copyfile(download(slug, sha, Path(tmp), opener) / MANIFEST, path)
    return json.loads(path.read_text())


def carry_edits(old: Path, new: Path, old_unpacked: dict[str, str],
                new_unpacked: dict[str, str]) -> tuple[list[str], list[str]]:
    """Copy each file changed or added in `old` since it was unpacked into
    `new`, so edits made through ~/.claude links into `current` survive the
    switch. A file whose unpacked copy differs between the two versions is a
    conflict. Returns (carried, conflicts), and copies nothing when there's a
    conflict."""
    now = files(new)
    carry, conflicts = [], []
    for rel, digest in files(old).items():
        if digest in (old_unpacked.get(rel), now.get(rel)):
            continue
        (carry if new_unpacked.get(rel) == old_unpacked.get(rel) else conflicts).append(rel)
    if conflicts:
        return [], sorted(conflicts)
    for rel in carry:
        (new / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old / rel, new / rel)
    return sorted(carry), []


def _edits_conflict(conflicts: list[str], stays: str) -> str:
    return (f"your edits to {', '.join(conflicts)} in ~/.assistant/app/current conflict with changes in "
            f"{stays}; copy them into your checkout, then delete those files from current, and the "
            f"next update, or app_update.py --force, puts that version's copy back")[:500]


def check_tree(tree: Path) -> tuple[bool, str]:
    """(True, "ok"), or (False, the first problem): a missing core file, a
    conflict marker in a file Assistant runs or installs, or a Python file that
    won't parse."""
    for name in REQUIRED_FILES:
        if not (tree / name).is_file():
            return False, f"{name} is missing"
    for prefix in self_update.SYNTAX_GATE_PATHS:
        start = tree / prefix
        paths = [start] if start.is_file() else sorted(p for p in start.rglob("*") if p.is_file())
        for path in paths:
            name = path.relative_to(tree).as_posix()
            source = path.read_bytes()
            line = self_update._conflict_marker_line(source.decode("utf-8", errors="replace"))
            if line:
                return False, f"conflict marker at {name}:{line}"
            if name.endswith(".py"):
                try:
                    compile(source, name, "exec", dont_inherit=True)
                except (SyntaxError, ValueError) as exc:
                    return False, f"{name}: {exc}"[:500]
    return True, "ok"


def starts(tree: Path) -> tuple[bool, str]:
    """(True, "ok") when the new copy's updater loads its imports and starts,
    so the next update can run; else (False, why)."""
    try:
        p = subprocess.run([sys.executable, "-I", str(tree / "bin/app_update.py"), "--help"],
                           capture_output=True, text=True, timeout=START_TIMEOUT_SEC, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, f"bin/app_update.py --help didn't finish in {START_TIMEOUT_SEC}s"
    if p.returncode:
        return False, f"bin/app_update.py won't start: {(p.stderr or p.stdout).strip()[-300:]}"
    return True, "ok"


def daemon_running() -> bool:
    """True when the opt-in single-process daemon is running. It runs the pulse
    inside itself, so an update can't restart it."""
    p = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{DAEMON_LABEL}"],
                       capture_output=True, text=True)
    return p.returncode == 0 and "state = running" in p.stdout


def target(link: Path) -> str | None:
    try:
        return os.readlink(link)
    except OSError:
        return None


def _point(link: Path, name: str) -> None:
    tmp = link.with_name(f".{link.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(name)
    os.replace(tmp, link)


def switch(root: Path, sha: str) -> str | None:
    """Point `current` at root/<sha> and `previous` at what `current` was.
    Returns the old commit, or None on a first install."""
    old = target(root / "current")
    if old and old != sha:
        _point(root / "previous", old)
    _point(root / "current", sha)
    return old


def restart_failed() -> bool:
    """install.sh leaves this note when it couldn't restart a running service."""
    return (Path(os.environ["HOME"]) / ".assistant" / "service-restart-failed").exists()


def prune(root: Path) -> list[str]:
    """Delete downloaded folders that `current` and `previous` don't point at.
    install.sh restarts every running service onto a new folder, so none of
    them still runs from a folder this deletes."""
    keep = {target(root / "current"), target(root / "previous")}
    removed = []
    for path in root.iterdir():
        if path.is_dir() and not path.is_symlink() and path.name not in keep \
                and (SHA.fullmatch(path.name) or path.name.startswith(".incoming-")):
            shutil.rmtree(path)
            removed.append(path.name)
    return sorted(removed)


def run_install(root: Path, *, from_pulse: bool) -> tuple[int, str]:
    """Run install.sh --apply from `current`, so every link and LaunchAgent it
    writes goes through `current`. From the pulse, install.sh skips reloading
    the pulse's own LaunchAgent and reads no answers."""
    current = root / "current"
    env = dict(os.environ)
    if from_pulse:
        env["ASSISTANT_SELF_UPDATE"] = "1"
    try:
        p = subprocess.run(["bash", str(current / "install.sh"), "--apply"],
                           cwd=str(current), env=env, capture_output=from_pulse, text=True,
                           timeout=INSTALL_TIMEOUT_SEC if from_pulse else None,
                           stdin=subprocess.DEVNULL if from_pulse else None)
    except subprocess.TimeoutExpired:
        return -1, f"install.sh --apply timed out after {INSTALL_TIMEOUT_SEC}s"
    return p.returncode, ((p.stderr or p.stdout or "")[-500:] if p.returncode else "")


def _agents() -> Path:
    return Path(os.environ["HOME"]) / "Library/LaunchAgents"


def _loaded(label: str) -> str | None:
    """launchctl's description of a loaded service, or None when it isn't loaded."""
    p = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def _reload(label: str, plist: Path, current: str) -> str | None:
    """Stop a service and start it again from its LaunchAgent file. None once
    launchctl shows it loaded from `current`, otherwise why it isn't."""
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
    gone_by = time.monotonic() + GONE_WAIT_SEC
    while _loaded(label) is not None and time.monotonic() < gone_by:
        time.sleep(0.2)
    for attempt in (["bootstrap", domain, str(plist)], ["bootstrap", domain, str(plist)],
                    ["load", str(plist)]):
        started = subprocess.run(["launchctl", *attempt], capture_output=True, text=True)
        if current in (_loaded(label) or ""):
            return None
        time.sleep(1)
    return started.stderr.strip() or "it isn't loaded from current afterwards"


def repoint_services(root: Path, skip: tuple[str, ...] = ()) -> list[str]:
    """Reload each Assistant LaunchAgent whose file runs from `current` but
    whose loaded copy doesn't, such as a service you started by hand before
    turning this on. install.sh only reloads the services it manages."""
    current = str(root / "current")
    moved = []
    for plist in sorted([*_agents().glob("com.assistant.*.plist"), *_agents().glob("com.mukul.assistant-*.plist")]):
        label = plist.stem
        try:
            if label in skip or current.encode() not in plist.read_bytes():
                continue
        except OSError:
            continue
        loaded = _loaded(label)
        if loaded is None or current in loaded:
            continue
        why = _reload(label, plist, current)
        moved.append(f"{label} (couldn't start: {why[:200]})" if why else label)
    return moved


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reload_pulse(pid: int, wait_sec: int = PULSE_WAIT_SEC) -> str | None:
    """Once the pulse run `pid` has ended, and no other pulse run has started,
    reload the pulse's LaunchAgent so the next run starts from `current`. None
    when that worked, otherwise why it didn't."""
    deadline = time.monotonic() + wait_sec
    while _alive(pid) or "state = running" in (_loaded(PULSE_LABEL) or ""):
        if time.monotonic() > deadline:
            return f"the pulse run {pid} didn't end within {wait_sec}s"
        time.sleep(1)
    return _reload(PULSE_LABEL, _agents() / f"{PULSE_LABEL}.plist", str(app_root() / "current"))


def _start_pulse_reload(root: Path) -> None:
    """Start a helper, outside this pulse's process group so it outlives the
    run, that reloads the pulse once this run ends."""
    log = Path(os.environ["HOME"]) / ".assistant/logs/app-update-pulse-reload.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as out:
        subprocess.Popen([sys.executable, "-I", str(root / "current/bin/app_update.py"),
                          "--reload-pulse", str(os.getpid())],
                         cwd=os.environ["HOME"], stdin=subprocess.DEVNULL, stdout=out,
                         stderr=subprocess.STDOUT, start_new_session=True)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _read_marker() -> dict:
    try:
        return json.loads(marker_path().read_text())
    except (OSError, ValueError):
        return {}


def _write_marker(data: dict) -> None:
    path = marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def _short(name: str | None) -> str:
    return (name or "")[:12]


def _move_services(root: Path, result: dict, marker: dict, *, from_pulse: bool,
                   plist_changed: bool = False) -> None:
    """Move every loaded Assistant service onto `current`. From the pulse,
    leave the pulse and the opt-in daemon alone, and start the helper that
    reloads the pulse once this run ends."""
    if result.get("error"):
        return
    result["moved_services"] = moved = repoint_services(
        root, (PULSE_LABEL, DAEMON_LABEL) if from_pulse else ())
    stuck = [m for m in moved if "couldn't start" in m]
    if stuck:
        result["error"] = "couldn't start " + "; ".join(stuck)
    if not from_pulse:
        return
    pulse = _loaded(PULSE_LABEL)
    if pulse is None:
        return
    on_current = str(root / "current") in pulse
    if on_current and not plist_changed:
        if marker.pop("pulse_reload_ts", None) is not None:
            _write_marker(marker)
        return
    if not on_current and marker.get("pulse_reload_ts") and not result.get("error"):
        result["error"] = ("the pulse still runs from outside current after a reload; see "
                           "~/.assistant/logs/app-update-pulse-reload.log")
    _start_pulse_reload(root)
    result["pulse_reload"] = "after this run"
    marker["pulse_reload_ts"] = time.time()
    _write_marker(marker)


def _linked(root: Path) -> bool:
    """True when ~/.claude/bin leads into `current`, as install.sh leaves it."""
    link = Path(os.environ["HOME"]) / ".claude/bin"
    return link.resolve() == (root / "current" / "bin").resolve()


def _rejected_key(sha: str) -> str:
    return f"{sha} python{sys.version_info[0]}.{sys.version_info[1]}"


def _install(root: Path, result: dict, marker: dict, sha: str, from_pulse: bool) -> None:
    rc, err = run_install(root, from_pulse=from_pulse)
    result.update(installed=True, install_rc=rc)
    if rc:
        result["error"] = err or f"install.sh --apply exited {rc}"
        marker.pop("installed", None)
    else:
        marker["installed"] = sha
        if restart_failed():
            result["error"] = "install.sh couldn't restart a running service; the next run tries again"
    _write_marker(marker)


def update(block: dict, *, now: float, from_pulse: bool, opener=None, force: bool = False) -> dict:
    """One update attempt. Returns what happened in the shape the pulse logs.
    Never raises for a network, archive, or install failure."""
    root = app_root()
    result: dict = {"attempted": True, "changed": False, "installed": False,
                    "skipped_reason": None, "source": "download"}
    marker = _read_marker()
    old = target(root / "current")
    result["from_sha"] = _short(old)
    if daemon_running():
        result.update(skipped_reason="daemon-running", error=(
            f"download updates don't support the opt-in single-process daemon; stop it for good with "
            f"launchctl disable gui/{os.getuid()}/{DAEMON_LABEL} and "
            f"launchctl bootout gui/{os.getuid()}/{DAEMON_LABEL}, or turn download updates off"))
        return result
    try:
        slug = repo_slug(block)
        result["remote"], result["branch"] = slug, BRANCH
        sha = latest_sha(slug, opener)
    except Exception as exc:  # noqa: BLE001 — any network or reply failure is reported, never raised
        result.update(skipped_reason="fetch-failed", error=f"could not read {BRANCH}: {exc}"[:500])
        return result
    result["to_sha"] = _short(sha)
    if marker.get("held") not in (None, sha) or (marker.get("held") and force and not from_pulse):
        if marker.get("held") == sha:
            result["ended_hold"] = _short(sha)
        marker.pop("held")
        _write_marker(marker)
    if old == sha and (root / sha).is_dir() or marker.get("held") == sha:
        if marker.get("held") == sha:
            result["skipped_reason"] = "rolled-back"
        if old and (marker.get("installed") != old or restart_failed() or not _linked(root)):
            _install(root, result, marker, old, from_pulse)
        if old:
            _move_services(root, result, marker, from_pulse=from_pulse)
        return result
    if marker.get("rejected") == _rejected_key(sha) \
            and now - marker.get("rejected_ts", 0) < REJECT_REMIND_SEC:
        result["skipped_reason"] = "syntax-fail-known"
        return result
    try:
        tree = download(slug, sha, root, opener)
    except Exception as exc:  # noqa: BLE001 — a cut-off or bad archive is reported, never raised
        result.update(skipped_reason="fetch-failed", error=f"could not download {sha[:12]}: {exc}"[:500])
        return result
    ok, detail = check_tree(tree)
    if ok:
        ok, detail = starts(tree)
    if not ok:
        shutil.rmtree(tree)
        marker.update(rejected=_rejected_key(sha), rejected_ts=now)
        _write_marker(marker)
        result.update(skipped_reason="syntax-fail", syntax_error=detail)
        return result
    if old and (root / old).is_dir():
        try:
            unpacked = manifest(slug, old, root, opener), manifest(slug, sha, root, opener)
        except Exception as exc:  # noqa: BLE001 — a failed download is reported, never raised
            result.update(skipped_reason="fetch-failed",
                          error=f"could not download {old[:12]} to find your edits: {exc}"[:500])
            return result
        carried, conflicts = carry_edits(root / old, tree, *unpacked)
        if conflicts:
            result.update(skipped_reason="local-edits", error=_edits_conflict(conflicts, f"main {sha[:12]}"))
            return result
        if carried:
            result["carried_edits"] = carried
    plist_changed = not (old and _same_file(root / old / SELF_PLIST, tree / SELF_PLIST))
    switch(root, sha)
    result["changed"] = True
    _install(root, result, marker, sha, from_pulse)
    _move_services(root, result, marker, from_pulse=from_pulse, plist_changed=plist_changed)
    if not result.get("error"):
        result["pruned"] = prune(root)
    return result


def maybe_update(*, now: float | None = None, force: bool = False,
                 interval_sec: int = DEFAULT_INTERVAL_SEC, from_pulse: bool = True,
                 opener=None, log=None) -> dict | None:
    """Throttled update with failure counting, like self_update.maybe_update.
    None when the setting is off, the hour isn't up, repeated failures have
    paused it, or another update is running."""
    block = settings()
    if block is None:
        return None
    now = time.time() if now is None else now
    lock = _locked()
    if lock is None:
        if log:
            log.info("self-update: another update is running")
        return None
    with lock:
        marker = _read_marker()
        last = marker.get("last_attempt_ts")
        if not force and last and now - last < interval_sec:
            return None
        marker["last_attempt_ts"] = now
        _write_marker(marker)
        watch = self_update._failwatch()
        context = f"download:{block.get('repo', DEFAULT_REPO)}"
        if watch and not force:
            paused_until = watch.backed_off(self_update.WATCH, now=now, context=context)
            if paused_until:
                if log:
                    log.info("self-update: paused after repeating the same failure")
                return None
        result = update(block, now=now, from_pulse=from_pulse, opener=opener, force=force)
    if log:
        log.info("self-update: %s", json.dumps({k: v for k, v in result.items() if k != "pruned"}))
    if watch and (result["skipped_reason"] not in ("syntax-fail-known", "rolled-back") or result.get("error")):
        problem = result.get("error") or result.get("syntax_error")
        if problem:
            watch.record_failure(self_update.WATCH, problem, now=now,
                                 cap=self_update.WATCH_CAP_SEC, context=context)
        else:
            watch.record_ok(self_update.WATCH, now=now)
    return result


def rollback(*, from_pulse: bool = False) -> dict:
    lock = _locked()
    if lock is None:
        return {"rolled_back": False, "error": "another update is running; try again in a minute"}
    with lock:
        return _rollback(from_pulse)


def _rollback(from_pulse: bool) -> dict:
    """Point `current` at `previous`, and hold back the version it left until
    main moves past it, so the next hourly update doesn't undo the rollback."""
    root = app_root()
    cur, prev = target(root / "current"), target(root / "previous")
    if not cur or not prev or not (root / prev).is_dir():
        return {"rolled_back": False, "error": f"there's no previous version in {root}"}
    try:
        slug = repo_slug(settings() or {})
        unpacked = manifest(slug, cur, root), manifest(slug, prev, root)
    except Exception as exc:  # noqa: BLE001 — a failed download is reported, never raised
        return {"rolled_back": False, "error": f"could not download {cur[:12]} to find your edits: {exc}"[:500]}
    carried, conflicts = carry_edits(root / cur, root / prev, *unpacked)
    if conflicts:
        return {"rolled_back": False, "error": _edits_conflict(conflicts, f"previous {prev[:12]}")}
    _point(root / "previous", cur)
    _point(root / "current", prev)
    marker = _read_marker()
    marker["held"] = cur
    result = {"rolled_back": True, "from_sha": _short(cur), "to_sha": _short(prev)}
    if carried:
        result["carried_edits"] = carried
    _install(root, result, marker, prev, from_pulse)
    return {k: v for k, v in result.items() if k != "installed"}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import logging

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--force", action="store_true", help="Update now, ignoring the hourly limit; ends a rollback hold.")
    ap.add_argument("--rollback", action="store_true", help="Point current back at previous.")
    ap.add_argument("--reload-pulse", type=int, metavar="PID", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if settings() is None:
        print('Download updates are off: ~/.assistant/config.json sets "self_update": {"download": false}. '
              "Remove that line to turn them on.", file=sys.stderr)
        return 2
    if args.reload_pulse:
        why = reload_pulse(args.reload_pulse)
        print(json.dumps({"pulse_reloaded": why is None, "error": why}))
        return 1 if why else 0
    if args.rollback:
        out = rollback()
    else:
        out = maybe_update(force=args.force, interval_sec=DEFAULT_INTERVAL_SEC,
                           from_pulse=False, log=logging.getLogger("app_update"))
    if out is None:
        print("Nothing ran: it ran less than an hour ago, another update is running, or repeated "
              "failures paused it. --force tries anyway, unless another update is running.", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 1 if out.get("error") or out.get("syntax_error") else 0


if __name__ == "__main__":
    sys.exit(main())
