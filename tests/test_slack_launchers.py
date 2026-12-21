"""The Slack launchers load tokens from ~/.zprofile even when the profile reads an unset variable."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

PROFILE = """\
() { local n=${commands[no-such-command-xyz]} }
export SLACK_BOT_TOKEN=token-from-profile
"""


def _stub(path: Path) -> None:
    path.write_text('#!/bin/sh\necho "BOT=$SLACK_BOT_TOKEN"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.mark.parametrize(
    "launcher, setup",
    [
        ("spawn-comms-listen.sh", lambda app: (app / "bin" / "comms-listen.py").write_text("")),
        ("spawn-slack-reactor.sh", lambda app: (app / "slack-reactor" / "node_modules").mkdir(parents=True)),
    ],
)
def test_launcher_passes_profile_token_past_unset_variable(tmp_path, launcher, setup):
    zsh = shutil.which("zsh")
    if not zsh:
        pytest.skip("zsh not installed")
    app = tmp_path / "app"
    (app / "bin").mkdir(parents=True)
    shutil.copy(REPO / "bin" / launcher, app / "bin" / launcher)
    setup(app)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    _stub(fakebin / "python3")
    _stub(fakebin / "node")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zprofile").write_text(PROFILE)

    done = subprocess.run(
        [zsh, str(app / "bin" / launcher)],
        capture_output=True, text=True, timeout=15,
        env={"HOME": str(home), "PATH": f"{fakebin}:/usr/bin:/bin"},
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "BOT=token-from-profile"
