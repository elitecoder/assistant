"""Today's Google Calendar events, read from each account's secret iCal address in your Keychain.

The address downloads the whole calendar as an iCal file. work_queue/ical_today.py picks out the events on your local
day, through uv, since reading repeating events needs the icalendar and recurring-ical-events libraries.
"""
from __future__ import annotations

import http.client
import urllib.error
import urllib.request

from work_queue import keychain, tools

ICALENDAR = "icalendar==7.3.0"
RECURRING = "recurring-ical-events==3.8.2"
TIMEOUT = 60


def download(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "assistant-work-queue"}),
                                timeout=TIMEOUT) as r:
        return r.read()


def calendar(account: str, url: str) -> bytes:
    """The calendar's iCal file. The error never shows the address, since anyone with it can read the calendar."""
    try:
        return download(url)
    except urllib.error.HTTPError as exc:
        fix = keychain.link_command(keychain.CALENDAR, account)
        raise tools.SourceError(f"Google Calendar answered {exc.code} for {account}'s secret iCal address. If you reset "
                                f"it, copy the new one and run {fix}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        why = tools.one_line(str(getattr(exc, "reason", exc)).replace(url, "its secret address"), 200)
        raise tools.SourceError(f"Couldn't download {account}'s calendar: {why}") from exc


def today(account: str, ics: bytes) -> list[dict]:
    cmd = ["uv", "run", "--no-project", "--quiet", "--with", ICALENDAR, "--with", RECURRING, "python",
           str(tools.REPO / "work_queue" / "ical_today.py"), account]
    found = tools.run_json(cmd, input=ics.decode("utf-8", "replace"))
    if not isinstance(found, list):
        raise tools.SourceError(f"The iCal reader answered in an unexpected format for {account}")
    return found


def rows(account: str) -> list[dict]:
    return today(account, calendar(account, keychain.read(keychain.CALENDAR, account)))
