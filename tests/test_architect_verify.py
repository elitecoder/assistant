"""Hermetic tests for `.architect/repo.json` and `tests/architect_verify.py`."""

from __future__ import annotations

import io
import json
import shlex
import subprocess
from pathlib import Path

import pytest

import architect_verify

REPO = Path(__file__).resolve().parents[1]
SHELL_CHARS = frozenset(";|&<>$`\n\r")


def _done(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _seed_reactor_tests(repo: Path, names: tuple[str, ...] = ("b.test.js", "a.test.js")) -> None:
    test_dir = repo / "slack-reactor" / "test"
    test_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        (test_dir / name).write_text("// test\n", encoding="utf-8")


# ─── worktree-setup ──────────────────────────────────────────────────────────


def test_worktree_setup_links_available_dirs_and_is_idempotent(tmp_path: Path):
    main_repo = tmp_path / "main"
    worktree = tmp_path / "wt"
    (main_repo / ".venv" / "bin").mkdir(parents=True)
    (main_repo / "tests" / "node_modules" / "pkg").mkdir(parents=True)
    (main_repo / "slack-reactor" / "node_modules" / "pkg").mkdir(parents=True)
    (worktree / "tests").mkdir(parents=True)
    (worktree / "slack-reactor").mkdir(parents=True)

    out1 = io.StringIO()
    assert architect_verify.worktree_setup(worktree, main_repo=main_repo, stream=out1) == 0
    for rel in architect_verify.WORKTREE_LINK_PATHS:
        dst = worktree / rel
        assert dst.is_symlink()
        assert dst.resolve() == (main_repo / rel).resolve()
        assert f"linked: {rel}" in out1.getvalue()

    out2 = io.StringIO()
    assert architect_verify.worktree_setup(worktree, main_repo=main_repo, stream=out2) == 0
    for rel in architect_verify.WORKTREE_LINK_PATHS:
        assert (worktree / rel).is_symlink()
        assert f"already linked: {rel}" in out2.getvalue()


def test_worktree_setup_never_overwrites_real_dirs_or_fails_on_missing_sources(tmp_path: Path):
    main_repo = tmp_path / "main"
    worktree = tmp_path / "wt"
    (main_repo / ".venv" / "bin").mkdir(parents=True)
    # tests/node_modules intentionally absent in main_repo (fresh CI checkout case)
    (main_repo / "slack-reactor" / "node_modules").mkdir(parents=True)

    # Pre-existing real .venv directory in worktree must be preserved untouched.
    marker = worktree / ".venv" / "marker.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("keep-me", encoding="utf-8")

    # Pre-existing symlink pointing elsewhere must also be kept untouched.
    other = tmp_path / "other-nm"
    other.mkdir()
    (worktree / "slack-reactor").mkdir(parents=True)
    (worktree / "slack-reactor" / "node_modules").symlink_to(other)

    out = io.StringIO()
    assert architect_verify.worktree_setup(worktree, main_repo=main_repo, stream=out) == 0
    assert not (worktree / ".venv").is_symlink()
    assert marker.read_text(encoding="utf-8") == "keep-me"
    assert (worktree / "slack-reactor" / "node_modules").resolve() == other.resolve()
    assert not (worktree / "tests" / "node_modules").exists()
    text = out.getvalue()
    assert "already present (kept): .venv" in text
    assert "skipped (absent in main checkout): tests/node_modules" in text
    assert "already present (kept symlink): slack-reactor/node_modules" in text


def test_worktree_setup_noop_in_primary_checkout(tmp_path: Path):
    repo = tmp_path / "primary"
    repo.mkdir()
    out = io.StringIO()
    assert architect_verify.worktree_setup(repo, main_repo=repo, stream=out) == 0
    assert "nothing to link" in out.getvalue()
    assert not (repo / ".venv").exists()


def test_resolve_main_repo_env_and_git_common_dir(tmp_path: Path):
    primary = tmp_path / "assistant"
    wt = primary / ".worktrees" / "feat"
    wt.mkdir(parents=True)

    # ARCHITECT_MAIN_REPO takes precedence over git invocation.
    called = []
    found_env = architect_verify.resolve_main_repo(
        wt,
        env={"ARCHITECT_MAIN_REPO": str(primary)},
        runner=lambda *a, **k: called.append(a) or _done(1),
    )
    assert found_env == primary.resolve()
    assert called == []

    # Relative --git-common-dir resolves cleanly against worktree.
    found_rel = architect_verify.resolve_main_repo(
        wt,
        env={},
        runner=lambda argv, **k: _done(0, stdout="../../.git\n"),
    )
    assert found_rel == primary.resolve()

    # Absolute --git-common-dir resolves cleanly too.
    found_abs = architect_verify.resolve_main_repo(
        wt,
        env={},
        runner=lambda argv, **k: _done(0, stdout=f"{primary / '.git'}\n"),
    )
    assert found_abs == primary.resolve()

    # Non-git directory returns None (worktree-setup exits 0 cleanly).
    out = io.StringIO()
    assert architect_verify.worktree_setup(
        wt,
        env={},
        runner=lambda argv, **k: _done(128, stderr="not a git repo"),
        stream=out,
    ) == 0
    assert "nothing to link" in out.getvalue()


# ─── resolve_base_ref & resolve_python_cmd ───────────────────────────────────


@pytest.mark.parametrize(
    ("valid_refs", "expected"),
    [
        ({"personal/main", "origin/main", "main"}, "personal/main"),
        ({"origin/main", "main"}, "origin/main"),
        ({"main"}, "main"),
    ],
)
def test_resolve_base_ref_preference_order(tmp_path: Path, valid_refs: set[str], expected: str):
    def fake_git(argv, **_kwargs):
        ref = argv[-1].removesuffix("^{commit}")
        return _done(0 if ref in valid_refs else 1)

    assert architect_verify.resolve_base_ref(tmp_path, runner=fake_git) == expected


def test_resolve_base_ref_explicit_and_missing(tmp_path: Path):
    def fake_git(argv, **_kwargs):
        ref = argv[-1].removesuffix("^{commit}")
        return _done(0 if ref == "abc1234" else 1)

    assert architect_verify.resolve_base_ref(tmp_path, base="abc1234", runner=fake_git) == "abc1234"
    with pytest.raises(ValueError, match="does not resolve"):
        architect_verify.resolve_base_ref(tmp_path, base="missing/ref", runner=fake_git)
    with pytest.raises(ValueError, match="personal/main, origin/main, main"):
        architect_verify.resolve_base_ref(tmp_path, runner=fake_git)


def test_resolve_python_cmd_prefers_complete_venv_else_uv_else_executable(tmp_path: Path):
    venv_py = tmp_path / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    # 1. Complete .venv wins.
    cmd = architect_verify.resolve_python_cmd(
        tmp_path,
        runner=lambda argv, **k: _done(0 if argv[0] == str(venv_py) else 1),
        which=lambda name: "/usr/local/bin/uv" if name == "uv" else None,
        executable="/usr/bin/python3",
    )
    assert cmd == [str(venv_py)]

    # 2. Stale .venv (missing a module) falls back to pinned `uv run --no-project --python 3.13`
    # when Python 3.13 is available, and drops `--python` gracefully when it is not.
    cmd_uv_313 = architect_verify.resolve_python_cmd(
        tmp_path,
        runner=lambda argv, **k: _done(0 if argv[:3] == ["/usr/local/bin/uv", "python", "find"] else 1),
        which=lambda name: "/usr/local/bin/uv" if name == "uv" else None,
        executable="/usr/bin/python3",
    )
    assert cmd_uv_313[:5] == ["/usr/local/bin/uv", "run", "--no-project", "--python", "3.13"]
    assert cmd_uv_313[-1] == "python"
    for pkg in architect_verify.PINNED_DEV_PACKAGES:
        assert pkg in cmd_uv_313

    cmd_uv_fallback = architect_verify.resolve_python_cmd(
        tmp_path,
        runner=lambda argv, **k: _done(1),
        which=lambda name: "/usr/local/bin/uv" if name == "uv" else None,
        executable="/usr/bin/python3",
    )
    assert cmd_uv_fallback[:3] == ["/usr/local/bin/uv", "run", "--no-project"]
    assert "--python" not in cmd_uv_fallback
    assert cmd_uv_fallback[-1] == "python"
    for pkg in architect_verify.PINNED_DEV_PACKAGES:
        assert pkg in cmd_uv_fallback

    # 3. Current executable with all required modules is reused directly.
    cmd_cur = architect_verify.resolve_python_cmd(
        tmp_path,
        runner=lambda argv, **k: _done(0 if argv[0] == "/custom/py" else 1),
        which=lambda name: "/usr/local/bin/uv" if name == "uv" else None,
        executable="/custom/py",
    )
    assert cmd_cur == ["/custom/py"]

    # 4. Without .venv or uv, falls back to executable.
    cmd_fb = architect_verify.resolve_python_cmd(
        tmp_path,
        runner=lambda argv, **k: _done(1),
        which=lambda _name: None,
        executable="/usr/bin/python3",
    )
    assert cmd_fb == ["/usr/bin/python3"]


# ─── unit ────────────────────────────────────────────────────────────────────


def test_unit_runs_pytest_and_sorted_reactor_tests(tmp_path: Path):
    _seed_reactor_tests(tmp_path, ("z.test.js", "a.test.js", "m.test.js"))
    venv_py = tmp_path / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        if len(argv) >= 2 and argv[1] == "-c":
            return _done(0)
        calls.append(list(argv))
        return _done(0)

    rc = architect_verify.run_unit(
        tmp_path,
        ("--", "-k", "smoke"),
        runner=fake_run,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
    )
    assert rc == 0
    assert calls == [
        [str(venv_py), "-m", "pytest", "tests", "-q", "-k", "smoke"],
        [
            "/usr/bin/node",
            "--test",
            "slack-reactor/test/a.test.js",
            "slack-reactor/test/m.test.js",
            "slack-reactor/test/z.test.js",
        ],
    ]


def test_unit_fails_closed_on_pytest_or_node_failure(tmp_path: Path):
    _seed_reactor_tests(tmp_path, ("only.test.js",))
    calls: list[list[str]] = []

    def fail_pytest(argv, **_kwargs):
        if len(argv) >= 2 and argv[1] == "-c":
            return _done(0)
        calls.append(list(argv))
        return _done(1 if "pytest" in argv else 0)

    assert architect_verify.run_unit(
        tmp_path,
        runner=fail_pytest,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        executable="/py",
    ) == 1
    assert len(calls) == 1, "Node tests must not run after pytest fails"

    calls.clear()

    def fail_node(argv, **_kwargs):
        if len(argv) >= 2 and argv[1] == "-c":
            return _done(0)
        calls.append(list(argv))
        return _done(3 if argv[0] == "/usr/bin/node" else 0)

    assert architect_verify.run_unit(
        tmp_path,
        runner=fail_node,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        executable="/py",
    ) == 3
    assert len(calls) == 2

    err = io.StringIO()
    assert architect_verify.run_unit(tmp_path, which=lambda _n: None, err_stream=err) == 2
    assert "node" in err.getvalue()


# ─── preflight ───────────────────────────────────────────────────────────────


def test_preflight_requires_tests_node_modules_with_actionable_hint(tmp_path: Path):
    _seed_reactor_tests(tmp_path)
    err = io.StringIO()
    rc = architect_verify.run_preflight(
        tmp_path,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        err_stream=err,
    )
    assert rc == 2
    assert "npm --prefix tests ci" in err.getvalue()


def test_preflight_runs_full_quality_chain_and_cleans_temp_report_dir(tmp_path: Path):
    _seed_reactor_tests(tmp_path, ("second.test.js", "first.test.js"))
    (tmp_path / "tests" / "node_modules").mkdir(parents=True)
    fake_chrome = tmp_path / "Google Chrome"
    fake_chrome.write_text("", encoding="utf-8")

    steps: list[tuple[list[str], dict | None]] = []

    def fake_run(argv, **kwargs):
        if argv[:1] == ["git"]:
            ref = argv[-1].removesuffix("^{commit}")
            return _done(0 if ref == "personal/main" else 1)
        if len(argv) >= 2 and argv[1] == "-c":
            # Modules present, Playwright bundled Chromium present.
            return _done(0)
        steps.append((list(argv), kwargs.get("env")))
        return _done(0)

    rc = architect_verify.run_preflight(
        tmp_path,
        runner=fake_run,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        executable="/py",
        chrome_path=fake_chrome,
    )
    assert rc == 0
    assert len(steps) == 7

    # Step 1: mutation shard validation
    assert steps[0][0] == ["/py", "-m", "pytest", "tests/test_mutation_shards.py", "-q"]

    # Step 2: Python + Work queue browser coverage
    assert steps[1][0][:4] == ["/py", "tests/run_python_coverage.py", "--output-dir", steps[1][0][3]]
    report_dir = Path(steps[1][0][3])
    assert not report_dir.exists(), "temporary report dir must be cleaned up on exit"
    assert steps[1][0][4:] == ["--pytest-args", "-q"]
    assert steps[1][1] is not None
    assert steps[1][1]["WQ_BROWSER_COVERAGE"] == str(report_dir / "work-queue" / "browser-v8.json")

    # Step 3: convert Work queue V8 coverage
    assert steps[2][0] == [
        "/usr/bin/node",
        "tests/browser_coverage.cjs",
        str(report_dir / "work-queue" / "browser-v8.json"),
        str(report_dir / "work-queue" / "istanbul.json"),
    ]

    # Step 4: dashboard browser drive (no --browser-executable when Playwright Chromium exists)
    assert steps[3][0] == [
        "/py",
        "tests/drive_dashboard_overview.py",
        "--output-dir",
        str(report_dir / "browser"),
        "--coverage-dir",
        str(report_dir / "browser"),
    ]

    # Step 5: convert dashboard V8 coverage
    assert steps[4][0] == [
        "/usr/bin/node",
        "tests/browser_coverage.cjs",
        str(report_dir / "browser" / "browser-v8.json"),
        str(report_dir / "browser" / "istanbul.json"),
    ]

    # Step 6: Slack reactor lcov run (sorted explicit paths, no shell glob)
    assert steps[5][0] == [
        "/usr/bin/node",
        "--test",
        "--experimental-test-coverage",
        "--test-reporter=spec",
        "--test-reporter-destination=stdout",
        "--test-reporter=lcov",
        f"--test-reporter-destination={report_dir / 'reactor.lcov'}",
        "slack-reactor/test/first.test.js",
        "slack-reactor/test/second.test.js",
    ]

    # Step 7: 100% new-code coverage gate
    assert steps[6][0] == [
        "/py",
        "tests/check_change_coverage.py",
        "--base",
        "personal/main",
        "--python-report",
        str(report_dir / "python.json"),
        "--browser-report",
        str(report_dir / "browser" / "istanbul.json"),
        "--work-queue-browser-report",
        str(report_dir / "work-queue" / "istanbul.json"),
        "--reactor-lcov",
        str(report_dir / "reactor.lcov"),
        "--output",
        str(report_dir / "changed-code.json"),
    ]


def test_preflight_keeps_explicit_report_dir_uses_chrome_fallback_and_fails_closed(tmp_path: Path):
    _seed_reactor_tests(tmp_path, ("a.test.js",))
    (tmp_path / "tests" / "node_modules").mkdir(parents=True)
    fake_chrome = tmp_path / "Google Chrome"
    fake_chrome.write_text("", encoding="utf-8")
    explicit_report = tmp_path / "reports"

    steps: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        if argv[:1] == ["git"]:
            return _done(0)
        if len(argv) >= 2 and argv[1] == "-c":
            # Modules present, but Playwright Chromium missing -> triggers Chrome fallback.
            return _done(1 if "sync_playwright" in argv[2] else 0)
        steps.append(list(argv))
        # Fail at step 4 (dashboard drive) to verify fail-closed propagation.
        return _done(4 if "tests/drive_dashboard_overview.py" in argv else 0)

    rc = architect_verify.run_preflight(
        tmp_path,
        base="origin/main",
        report_dir=explicit_report,
        runner=fake_run,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        executable="/py",
        chrome_path=fake_chrome,
    )
    assert rc == 4
    assert explicit_report.is_dir(), "explicit --report-dir must not be deleted"
    assert len(steps) == 4, "preflight must stop immediately after a failing step"
    assert "--browser-executable" in steps[3]
    assert str(fake_chrome) in steps[3]


# ─── .architect/repo.json contract ───────────────────────────────────────────


def test_worktree_setup_repairs_broken_symlinks_and_handles_symlink_loops(tmp_path: Path):
    main_repo = tmp_path / "main"
    worktree = tmp_path / "wt"
    (main_repo / "tests" / "node_modules" / "pkg").mkdir(parents=True)
    # .venv intentionally absent in main_repo; tests/node_modules exists; slack-reactor/node_modules loops.
    (worktree / "tests").mkdir(parents=True)
    (worktree / "slack-reactor").mkdir(parents=True)

    # Broken symlink whose source does NOT exist in main_repo -> must not report "already linked".
    (worktree / ".venv").symlink_to(main_repo / ".venv")
    # Broken symlink whose target moved, while main_repo/tests/node_modules exists -> repaired.
    (worktree / "tests" / "node_modules").symlink_to(tmp_path / "deleted-old-target")
    # Self-referential symlink loop -> must not crash under Python 3.9-3.12 (RuntimeError) or 3.13+ (OSError).
    loop_path = worktree / "slack-reactor" / "node_modules"
    loop_path.symlink_to(loop_path)

    out = io.StringIO()
    assert architect_verify.worktree_setup(worktree, main_repo=main_repo, stream=out) == 0
    text = out.getvalue()
    assert "broken symlink (absent in main checkout): .venv" in text
    assert "already linked: .venv" not in text
    assert "repaired broken symlink: tests/node_modules" in text
    assert (worktree / "tests" / "node_modules").exists()
    assert (worktree / "tests" / "node_modules").resolve() == (main_repo / "tests" / "node_modules").resolve()
    assert "broken symlink (absent in main checkout): slack-reactor/node_modules" in text


def test_unit_targeted_path_runs_single_py_or_js_file(tmp_path: Path):
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        if len(argv) >= 2 and argv[1] == "-c":
            return _done(0)
        calls.append(list(argv))
        return _done(0)

    assert architect_verify.run_unit(
        tmp_path,
        target_path="tests/test_architect_verify.py",
        runner=fake_run,
        which=lambda _n: None,  # node not needed for a single .py test
        executable="/py",
    ) == 0
    assert calls == [["/py", "-m", "pytest", "tests/test_architect_verify.py", "-q"]]

    calls.clear()
    assert architect_verify.run_unit(
        tmp_path,
        target_path="slack-reactor/test/a.test.js",
        runner=fake_run,
        which=lambda name: "/usr/bin/node" if name == "node" else None,
        executable="/py",
    ) == 0
    assert calls == [["/usr/bin/node", "--test", "slack-reactor/test/a.test.js"]]


def test_repo_json_matches_architect_schema_and_points_to_wrapper():
    cfg_path = REPO / ".architect" / "repo.json"
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert cfg["schemaVersion"] == 1
    assert cfg["name"] == "assistant"
    assert set(cfg) <= {"schemaVersion", "name", "testFilePatterns", "commands", "pr", "packs"}
    assert cfg["testFilePatterns"] == ["tests/**", "slack-reactor/test/**", "evals/**"]
    assert cfg["pr"] == {"versionTags": False}
    assert cfg["pr"]["versionTags"] is False
    assert cfg["packs"] == []

    expected_slots = {
        "worktreeSetup": ["python3", "tests/architect_verify.py", "worktree-setup"],
        "unit": ["python3", "tests/architect_verify.py", "unit", "--path", "{path}"],
        "lintVerify": ["python3", "tests/architect_verify.py", "preflight"],
    }
    assert set(cfg["commands"]) == set(expected_slots)
    for slot, expected_tokens in expected_slots.items():
        entry = cfg["commands"][slot]
        assert isinstance(entry, dict)
        run = entry["run"]
        assert isinstance(run, str) and run.strip()
        assert not (set(run) & SHELL_CHARS), f"{slot} contains shell metacharacter"
        tokens = shlex.split(run)
        assert tokens == expected_tokens
        timeout = entry["timeoutMinutes"]
        assert isinstance(timeout, int) and not isinstance(timeout, bool) and timeout >= 1
