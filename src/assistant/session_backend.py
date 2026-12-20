"""The program Assistant keeps its agent sessions in: cmux (default) or Rex.

Every script that runs cmux works out cmux's path as it always did and passes it
through `cli()`. Unless Rex is chosen, `cli()` hands that path straight back, so
nothing about cmux changes. When Rex is chosen, `cli()` hands back
`bin/rex_backend.py`, which answers the same commands from Rex:

  - `ASSISTANT_SESSION_BACKEND=rex` (or `cmux`) in the environment takes precedence;
  - otherwise `{"sessions": {"backend": "rex"}}` (or `"cmux"`) in
    `~/.assistant/config.json` selects the backend (in both Default and Pro mode);
  - when unset, invalid, or unreadable, `"cmux"` is used.

A script asks once, when it starts, inside a `try`: if this module can't be
loaded, or anything goes wrong asking, the script runs cmux, as it did before
this module existed. A job that keeps running follows a changed setting the next
time it starts. Standard library only; Python 3.9+ compatible.
"""
from __future__ import annotations

import os
from pathlib import Path

CMUX = "cmux"
REX = "rex"
BACKENDS = (CMUX, REX)
REX_CLI = str(Path(__file__).resolve().parents[2] / "bin" / "rex_backend.py")


def backend() -> str:
    """"rex" when sessions are kept in Rex, else "cmux"."""
    override = (os.environ.get("ASSISTANT_SESSION_BACKEND") or "").strip().lower()
    if override in BACKENDS:
        return override
    try:
        from assistant import mode  # noqa: PLC0415
        chosen = mode.session_backend()
    except Exception:  # noqa: BLE001 - see the module's docstring
        return CMUX
    return chosen if chosen in BACKENDS else CMUX


def cli(cmux: str) -> str:
    """The command to run for a session-tool call: `cmux`, the path the caller
    would have run, unless sessions are kept in Rex."""
    return REX_CLI if backend() == REX else cmux
