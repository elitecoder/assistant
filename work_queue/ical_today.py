"""Today's events in an iCal file, as Work queue calendar rows. work_queue/inputs/gcal.py runs it through uv, with the
iCal file on standard input, because the Work queue itself needs nothing outside Python's standard library:

    uv run --no-project --with icalendar==7.3.0 --with recurring-ical-events==3.8.2 \\
        python work_queue/ical_today.py you@gmail.com < calendar.ics

recurring-ical-events turns each repeating event into the day's occurrences, with its skipped dates (EXDATE) and moved
occurrences (RECURRENCE-ID) applied, which is what Google Calendar shows. It prints the rows as JSON.
"""
from __future__ import annotations

import base64
import json
import sys
from datetime import date, datetime, time, timedelta, timezone

import icalendar
import recurring_ical_events

MAX = 50
# How Google Calendar shortens a calendar's address inside an event link's eid.
SHORT = (("@gmail.com", "@m"), ("@group.calendar.google.com", "@g"))


def local(value) -> datetime:
    """A start as a local time: an all-day date starts at local midnight, and a floating time is local already."""
    if not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    return value.astimezone()


def when(start) -> str:
    return "All day" if not isinstance(start, datetime) else local(start).strftime("%-I:%M %p")


def link(event, account: str, repeats: set[str]) -> str:
    """The event's Google Calendar link. An occurrence of a repeating event links to that occurrence. An event Google
    didn't make (an invitation from another calendar) has no Google id, so it opens your calendar on its day."""
    uid, start = str(event.get("UID", "")), event["DTSTART"].dt
    if not uid.endswith("@google.com"):
        day = local(start)
        return f"https://calendar.google.com/calendar/r/day/{day:%Y/%-m/%-d}?authuser={account}"
    eid = uid[:-len("@google.com")]
    if uid in repeats:
        original = event.get("RECURRENCE-ID", event["DTSTART"]).dt
        eid += "_" + (original.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") if isinstance(original, datetime)
                      else original.strftime("%Y%m%d"))
    calendar = account
    for long, short in SHORT:
        if calendar.endswith(long):
            calendar = calendar[:-len(long)] + short
    return "https://www.google.com/calendar/event?eid=" + base64.urlsafe_b64encode(f"{eid} {calendar}".encode()).decode().rstrip("=")


def declined(event, account: str) -> bool:
    attendees = event.get("ATTENDEE") or []
    attendees = attendees if isinstance(attendees, list) else [attendees]
    return any(str(a).lower() == f"mailto:{account.lower()}" and str(a.params.get("PARTSTAT", "")).upper() == "DECLINED"
               for a in attendees)


def rows(ics: bytes, account: str, today: date) -> list[dict]:
    cal = icalendar.Calendar.from_ical(ics)
    repeats = {str(e.get("UID")) for e in cal.walk("VEVENT") if "RRULE" in e or "RDATE" in e}
    start = local(today)
    events = [e for e in recurring_ical_events.of(cal).between(start, local(today + timedelta(days=1)))
              if str(e.get("STATUS", "")).upper() != "CANCELLED"]
    events.sort(key=lambda e: local(e["DTSTART"].dt))
    return [{"account": account, "title": str(e.get("SUMMARY") or "") or "(no title)", "when": when(e["DTSTART"].dt),
             "link": link(e, account, repeats), "declined": declined(e, account)} for e in events[:MAX]]


if __name__ == "__main__":
    print(json.dumps(rows(sys.stdin.buffer.read(), sys.argv[1], date.today())))
