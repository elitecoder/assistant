"""Checks for the Slack launchers (bin/spawn-comms-listen.sh, bin/spawn-slack-reactor.sh) loading ~/.zprofile."""

T = "tests/test_slack_launchers.py::test_launcher_passes_profile_token_past_unset_variable"
LINE = '[ -f "$HOME/.zprofile" ] && { set +u; . "$HOME/.zprofile"; set -u; } >/dev/null 2>&1 || true\n'
STRICT = '[ -f "$HOME/.zprofile" ] && { . "$HOME/.zprofile"; set -u; } >/dev/null 2>&1 || true\n'

CHECKS = (
    (
        "comms launcher loads the profile's token past an unset variable",
        "bin/spawn-comms-listen.sh",
        LINE,
        STRICT,
        T,
    ),
    (
        "reactor launcher loads the profile's token past an unset variable",
        "bin/spawn-slack-reactor.sh",
        LINE,
        STRICT,
        T,
    ),
)
