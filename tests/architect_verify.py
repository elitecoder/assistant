"""Architect plug-and-play worktree setup, unit runner, and CI-parity preflight wrapper.

Stdlib-only helper invoked by `.architect/repo.json` command slots using direct
argv subprocess calls (never `shell=True`).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence, TextIO

REPO = Path(__file__).resolve().parents[1]
WORKTREE_LINK_PATHS = (".venv", "tests/node_modules", "slack-reactor/node_modules")
DEFAULT_BASE_CANDIDATES = ("personal/main", "origin/main", "main")
MACOS_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")

# Matches `.github/workflows/quality.yml` so local runs stay in lockstep with CI.
PINNED_UV_PYTHON = "3.13"
PINNED_DEV_PACKAGES = (
    "pytest==9.1.1",
    "pytest-cov==7.1.0",
    "coverage==7.16.1",
    "playwright==1.63.0",
    "icalendar==7.3.0",
    "recurring-ical-events==3.8.2",
)
UNIT_REQUIRED_MODULES = (
    "pytest",
    "coverage",
    "playwright",
    "icalendar",
    "recurring_ical_events",
)
PREFLIGHT_REQUIRED_MODULES = (
    "pytest",
    "pytest_cov",
    "coverage",
    "playwright",
    "icalendar",
    "recurring_ical_events",
)
_GIT_ENV_DROP = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
})

Runner = Callable[..., subprocess.CompletedProcess]
Which = Callable[[str], Optional[str]]


def _clean_git_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if k not in _GIT_ENV_DROP}


def resolve_main_repo(
    worktree: Path,
    *,
    main_repo: Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Runner = subprocess.run,
) -> Path | None:
    """Resolve the primary checkout root for a linked git worktree."""
    if main_repo is not None:
        return Path(main_repo).expanduser().resolve()
    env_map = os.environ if env is None else env
    override = env_map.get("ARCHITECT_MAIN_REPO", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    res = runner(
        ["git", "-C", str(worktree), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
        env=_clean_git_env(env_map),
    )
    if res.returncode != 0 or not (res.stdout or "").strip():
        return None
    common = Path(res.stdout.strip())
    common_resolved = (common if common.is_absolute() else (worktree / common)).resolve()
    if common_resolved.name == ".git":
        return common_resolved.parent
    return None


def worktree_setup(
    worktree: Path,
    *,
    main_repo: Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Runner = subprocess.run,
    stream: TextIO | None = None,
) -> int:
    """Idempotently symlink shared dependency dirs from the primary checkout into a linked worktree."""
    out = sys.stdout if stream is None else stream
    wt = worktree.resolve()
    primary = resolve_main_repo(wt, main_repo=main_repo, env=env, runner=runner)
    if primary is None:
        print("worktree-setup: primary checkout not found; nothing to link.", file=out)
        return 0
    primary = primary.resolve()
    if wt == primary:
        print(f"worktree-setup: primary checkout ({wt}); nothing to link.", file=out)
        return 0

    for rel in WORKTREE_LINK_PATHS:
        src = primary / rel
        dst = wt / rel
        if dst.is_symlink():
            if not dst.exists():
                if src.exists():
                    dst.unlink()
                    dst.symlink_to(src, target_is_directory=src.is_dir())
                    print(f"worktree-setup: repaired broken symlink: {rel} -> {src}", file=out)
                else:
                    print(f"worktree-setup: broken symlink (absent in main checkout): {rel}", file=out)
                continue
            try:
                same_target = dst.resolve() == src.resolve()
            except (OSError, RuntimeError):
                same_target = False
            if same_target:
                print(f"worktree-setup: already linked: {rel} -> {src}", file=out)
            else:
                print(f"worktree-setup: already present (kept symlink): {rel}", file=out)
            continue
        if dst.exists():
            print(f"worktree-setup: already present (kept): {rel}", file=out)
            continue
        if not src.exists():
            print(f"worktree-setup: skipped (absent in main checkout): {rel}", file=out)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src, target_is_directory=src.is_dir())
        print(f"worktree-setup: linked: {rel} -> {src}", file=out)
    return 0


def _python_has_modules(
    python_exe: str,
    modules: Sequence[str],
    *,
    runner: Runner = subprocess.run,
) -> bool:
    code = f"import {', '.join(modules)}"
    try:
        res = runner(
            [python_exe, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return res.returncode == 0


def _uv_has_python(
    uv_bin: str,
    version: str,
    *,
    runner: Runner = subprocess.run,
) -> bool:
    try:
        res = runner(
            [uv_bin, "python", "find", version],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return res.returncode == 0


def resolve_python_cmd(
    repo: Path,
    required_modules: Sequence[str] = UNIT_REQUIRED_MODULES,
    *,
    runner: Runner = subprocess.run,
    which: Which = shutil.which,
    executable: str | None = None,
) -> list[str]:
    """Select the worktree `.venv` Python when complete, else `sys.executable` or `uv run`."""
    venv_python = repo / ".venv" / "bin" / "python"
    if venv_python.is_file() and _python_has_modules(str(venv_python), required_modules, runner=runner):
        return [str(venv_python)]
    current = executable or sys.executable
    if current and _python_has_modules(current, required_modules, runner=runner):
        return [current]
    uv_bin = which("uv")
    if uv_bin:
        py_args = (
            ["--python", PINNED_UV_PYTHON]
            if _uv_has_python(uv_bin, PINNED_UV_PYTHON, runner=runner)
            else []
        )
        with_args = [arg for pkg in PINNED_DEV_PACKAGES for arg in ("--with", pkg)]
        return [uv_bin, "run", "--no-project", *py_args, *with_args, "python"]
    return [current]


def collect_reactor_tests(repo: Path) -> list[str]:
    """Return sorted repo-relative paths for all `slack-reactor/test/*.test.js` files."""
    test_dir = repo / "slack-reactor" / "test"
    if not test_dir.is_dir():
        raise ValueError(f"Slack reactor test directory not found: {test_dir}")
    tests = sorted(p.relative_to(repo).as_posix() for p in test_dir.glob("*.test.js") if p.is_file())
    if not tests:
        raise ValueError(f"No *.test.js files found under {test_dir}")
    return tests


def resolve_base_ref(
    repo: Path,
    base: str | None = None,
    *,
    candidates: Sequence[str] = DEFAULT_BASE_CANDIDATES,
    runner: Runner = subprocess.run,
) -> str:
    """Resolve `--base` or pick the first resolvable ref from `personal/main`, `origin/main`, `main`."""
    clean_env = _clean_git_env()
    if base is not None:
        res = runner(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
            env=clean_env,
        )
        if res.returncode != 0:
            raise ValueError(f"Base ref does not resolve to a commit: {base}")
        return base
    for ref in candidates:
        res = runner(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
            env=clean_env,
        )
        if res.returncode == 0:
            return ref
    tried = ", ".join(candidates)
    raise ValueError(f"Could not resolve a base ref (tried {tried}); pass --base <ref>")


def dashboard_browser_args(
    python_cmd: Sequence[str],
    *,
    runner: Runner = subprocess.run,
    chrome_path: Path = MACOS_CHROME,
) -> list[str]:
    """Use Playwright's bundled Chromium by default (CI parity), falling back to Chrome if installed."""
    probe = (
        "import os; from playwright.sync_api import sync_playwright; "
        "pw = sync_playwright().start(); exe = pw.chromium.executable_path; pw.stop(); "
        "raise SystemExit(0 if os.path.isfile(exe) else 1)"
    )
    try:
        res = runner(
            [*python_cmd, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        res = None
    if res is not None and res.returncode == 0:
        return []
    if chrome_path.is_file():
        return ["--browser-executable", str(chrome_path)]
    return []


def run_unit(
    repo: Path,
    extra_pytest_args: Sequence[str] = (),
    *,
    target_path: str | None = None,
    runner: Runner = subprocess.run,
    which: Which = shutil.which,
    executable: str | None = None,
    err_stream: TextIO | None = None,
) -> int:
    """Run one test file when ``target_path`` is set, else full Python pytest + Slack reactor Node tests."""
    err = sys.stderr if err_stream is None else err_stream
    extra = list(extra_pytest_args)
    if extra and extra[0] == "--":
        extra = extra[1:]

    if target_path:
        if target_path.endswith((".js", ".mjs", ".cjs")):
            node_bin = which("node")
            if not node_bin:
                print("unit: `node` is not on PATH.", file=err)
                return 2
            node_res = runner([node_bin, "--test", target_path], cwd=repo, check=False)
            return node_res.returncode
        python_cmd = resolve_python_cmd(
            repo,
            UNIT_REQUIRED_MODULES,
            runner=runner,
            which=which,
            executable=executable,
        )
        py_res = runner([*python_cmd, "-m", "pytest", target_path, "-q", *extra], cwd=repo, check=False)
        return py_res.returncode

    node_bin = which("node")
    if not node_bin:
        print("unit: `node` is not on PATH.", file=err)
        return 2
    reactor_tests = collect_reactor_tests(repo)
    python_cmd = resolve_python_cmd(
        repo,
        UNIT_REQUIRED_MODULES,
        runner=runner,
        which=which,
        executable=executable,
    )

    py_res = runner([*python_cmd, "-m", "pytest", "tests", "-q", *extra], cwd=repo, check=False)
    if py_res.returncode != 0:
        return py_res.returncode

    node_res = runner([node_bin, "--test", *reactor_tests], cwd=repo, check=False)
    return node_res.returncode


def run_preflight(
    repo: Path,
    *,
    base: str | None = None,
    report_dir: Path | None = None,
    runner: Runner = subprocess.run,
    which: Which = shutil.which,
    executable: str | None = None,
    chrome_path: Path = MACOS_CHROME,
    err_stream: TextIO | None = None,
) -> int:
    """Run the full `quality.yml` verification chain (mutation check validation, coverage, browser, reactor, gate)."""
    err = sys.stderr if err_stream is None else err_stream
    node_bin = which("node")
    if not node_bin:
        print("preflight: `node` is not on PATH.", file=err)
        return 2
    if not (repo / "tests" / "node_modules").exists():
        print(
            "preflight: tests/node_modules is missing (required by tests/browser_coverage.cjs). "
            "Run: npm --prefix tests ci --no-audit --no-fund",
            file=err,
        )
        return 2

    base_ref = resolve_base_ref(repo, base, runner=runner)
    reactor_tests = collect_reactor_tests(repo)
    python_cmd = resolve_python_cmd(
        repo,
        PREFLIGHT_REQUIRED_MODULES,
        runner=runner,
        which=which,
        executable=executable,
    )
    browser_args = dashboard_browser_args(python_cmd, runner=runner, chrome_path=chrome_path)

    if report_dir is not None:
        report_dir.mkdir(parents=True, exist_ok=True)
        ctx = nullcontext(str(report_dir.resolve()))
    else:
        ctx = tempfile.TemporaryDirectory(prefix="assistant-architect-verify-")

    with ctx as raw_report:
        report = Path(raw_report)
        wq_dir = report / "work-queue"
        browser_dir = report / "browser"
        wq_dir.mkdir(parents=True, exist_ok=True)
        browser_dir.mkdir(parents=True, exist_ok=True)

        wq_v8 = wq_dir / "browser-v8.json"
        wq_istanbul = wq_dir / "istanbul.json"
        browser_v8 = browser_dir / "browser-v8.json"
        browser_istanbul = browser_dir / "istanbul.json"
        reactor_lcov = report / "reactor.lcov"
        python_report = report / "python.json"
        changed_report = report / "changed-code.json"

        wq_env = {**os.environ, "WQ_BROWSER_COVERAGE": str(wq_v8)}
        steps: list[tuple[list[str], dict[str, str] | None]] = [
            (
                [*python_cmd, "-m", "pytest", "tests/test_mutation_shards.py", "-q"],
                None,
            ),
            (
                [*python_cmd, "tests/run_python_coverage.py", "--output-dir", str(report), "--pytest-args", "-q"],
                wq_env,
            ),
            (
                [node_bin, "tests/browser_coverage.cjs", str(wq_v8), str(wq_istanbul)],
                None,
            ),
            (
                [
                    *python_cmd,
                    "tests/drive_dashboard_overview.py",
                    "--output-dir",
                    str(browser_dir),
                    "--coverage-dir",
                    str(browser_dir),
                    *browser_args,
                ],
                None,
            ),
            (
                [node_bin, "tests/browser_coverage.cjs", str(browser_v8), str(browser_istanbul)],
                None,
            ),
            (
                [
                    node_bin,
                    "--test",
                    "--experimental-test-coverage",
                    "--test-reporter=spec",
                    "--test-reporter-destination=stdout",
                    "--test-reporter=lcov",
                    f"--test-reporter-destination={reactor_lcov}",
                    *reactor_tests,
                ],
                None,
            ),
            (
                [
                    *python_cmd,
                    "tests/check_change_coverage.py",
                    "--base",
                    base_ref,
                    "--python-report",
                    str(python_report),
                    "--browser-report",
                    str(browser_istanbul),
                    "--work-queue-browser-report",
                    str(wq_istanbul),
                    "--reactor-lcov",
                    str(reactor_lcov),
                    "--output",
                    str(changed_report),
                ],
                None,
            ),
        ]

        for argv, step_env in steps:
            kwargs: dict[str, object] = {"cwd": repo, "check": False}
            if step_env is not None:
                kwargs["env"] = step_env
            res = runner(argv, **kwargs)
            if res.returncode != 0:
                return res.returncode

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    wt_p = sub.add_parser("worktree-setup", help="Symlink shared dev deps from the primary checkout.")
    wt_p.add_argument("--main-repo", type=Path, default=None, help="Override primary checkout root.")

    unit_p = sub.add_parser("unit", help="Run Python pytest suite and Slack reactor Node tests (or one --path).")
    unit_p.add_argument("--path", dest="target_path", default=None, help="Run one specific .py or .js test file.")
    unit_p.add_argument("pytest_args", nargs=argparse.REMAINDER, help="Extra pytest args (prefix with --).")

    pre_p = sub.add_parser("preflight", help="Run the full quality.yml verification chain.")
    pre_p.add_argument("--base", default=None, help="Git base ref for new-code coverage.")
    pre_p.add_argument("--report-dir", type=Path, default=None, help="Keep coverage artifacts here.")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    repo: Path | None = None,
    runner: Runner = subprocess.run,
    which: Which = shutil.which,
) -> int:
    args = build_parser().parse_args(argv)
    root = (repo or REPO).resolve()
    try:
        if args.command == "worktree-setup":
            return worktree_setup(root, main_repo=args.main_repo, runner=runner)
        if args.command == "unit":
            return run_unit(root, args.pytest_args, target_path=args.target_path, runner=runner, which=which)
        if args.command == "preflight":
            return run_preflight(
                root,
                base=args.base,
                report_dir=args.report_dir,
                runner=runner,
                which=which,
            )
    except ValueError as exc:
        print(f"architect_verify: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
