"""Gmail over IMAP, Google Calendar from its secret iCal address, and their secrets in the Keychain.

A FakeGmail server, a fake `security`, and a fake calendar download stand in for Google and your Keychain; nothing
here reaches real mail, a real calendar, or the real Keychain."""
from __future__ import annotations

import base64
import imaplib
import socket
import sys
import urllib.error
import runpy
import time
from datetime import date, datetime, time as clock, timedelta, timezone

import pytest

from fake_gmail import ACCT, PASSWORD, fake_security, keychain_items, mail  # noqa: F401
from work_queue import gmail_imap, ical_today, keychain, tools
from work_queue.inputs import gcal, gmail
from work_queue_fakes import calls, wq  # noqa: F401

URL = "https://calendar.google.com/calendar/ical/me%40example.com/private-0123456789abcdef/basic.ics"


# ─── the Keychain ────────────────────────────────────────────────────────────

def test_a_secret_is_saved_read_and_removed_without_ever_being_on_a_command_line(wq):
    fake_security(wq.bin)
    keychain.save(keychain.GMAIL, ACCT, PASSWORD)
    keychain.save(keychain.CALENDAR, ACCT, URL)
    assert keychain_items(wq.bin) == {(keychain.GMAIL, ACCT): PASSWORD, (keychain.CALENDAR, ACCT): URL}
    assert keychain.read(keychain.GMAIL, ACCT) == PASSWORD and keychain.has(keychain.CALENDAR, ACCT)
    assert keychain.delete(keychain.GMAIL, ACCT) and not keychain.delete(keychain.GMAIL, ACCT)
    assert not keychain.has(keychain.GMAIL, ACCT)
    log = "\n".join(calls(wq.bin, "security"))
    assert PASSWORD not in log and "private-0123456789abcdef" not in log
    assert calls(wq.bin, "security")[0] == "-i", "saving sends the secret on standard input"


def test_a_missing_item_names_the_command_that_adds_it(wq):
    fake_security(wq.bin)
    with pytest.raises(keychain.Missing) as found:
        keychain.read(keychain.GMAIL, ACCT)
    assert str(found.value) == (f"{ACCT} has no Gmail app password in your Keychain. "
                                f"Run bin/work-queue-setup.py link gmail --account {ACCT}")
    with pytest.raises(keychain.Missing, match=f"link calendar --account {ACCT}$"):
        keychain.read(keychain.CALENDAR, ACCT)


@pytest.mark.parametrize("secret, account", [('pass"word', ACCT), ("pass word", ACCT), ("back\\slash", ACCT),
                                             ("", ACCT), (PASSWORD, 'me"@example.com'), (PASSWORD, "")])
def test_a_secret_or_account_security_can_not_quote_is_refused_before_anything_runs(wq, secret, account):
    fake_security(wq.bin)
    with pytest.raises(ValueError):
        keychain.save(keychain.GMAIL, account, secret)
    assert calls(wq.bin, "security") == []


def test_a_keychain_that_fails_says_so(wq):
    script = fake_security(wq.bin)
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('security: locked\\n')\nsys.exit(51)\n")
    with pytest.raises(tools.SourceError, match=f"couldn't read the Gmail app password for {ACCT}: security: locked"):
        keychain.read(keychain.GMAIL, ACCT)
    with pytest.raises(tools.SourceError, match="couldn't read"):
        keychain.has(keychain.GMAIL, ACCT)
    with pytest.raises(tools.SourceError, match=f"didn't save the Gmail app password for {ACCT}"):
        keychain.save(keychain.GMAIL, ACCT, PASSWORD)
    with pytest.raises(tools.SourceError, match="couldn't remove"):
        keychain.delete(keychain.GMAIL, ACCT)
    script.unlink()
    with pytest.raises(tools.ToolMissing, match="security tool isn't installed"):
        keychain.read(keychain.GMAIL, ACCT)


def test_a_keychain_that_hangs_is_an_error(wq, monkeypatch):
    script = fake_security(wq.bin)
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(10)\n")
    monkeypatch.setattr(keychain, "TIMEOUT", 1)
    with pytest.raises(tools.SourceError, match="didn't answer within 1 seconds"):
        keychain.read(keychain.GMAIL, ACCT)


# ─── Gmail's IMAP ────────────────────────────────────────────────────────────

def test_a_wrong_app_password_says_to_link_again_and_never_shows_the_password(mail, wq):
    fake_security(wq.bin, {(keychain.GMAIL, ACCT): "wrongwrongwrongw"})
    with pytest.raises(tools.SourceError) as found:
        gmail.rows(ACCT)
    assert str(found.value) == (f"Gmail didn't accept the app password for {ACCT} ([AUTHENTICATIONFAILED] Invalid "
                                f"credentials (Failure)). Create a new app password, then run "
                                f"bin/work-queue-setup.py link gmail --account {ACCT}")
    assert "wrongwrong" not in str(found.value)


def test_an_account_with_no_app_password_names_the_link_command(mail, wq):
    fake_security(wq.bin)
    with pytest.raises(keychain.Missing, match=f"Run bin/work-queue-setup.py link gmail --account {ACCT}"):
        gmail.rows(ACCT)
    assert mail.log == [], "it never connects without a password"


def test_gmail_hiding_all_mail_or_trash_from_imap_says_how_to_show_them(mail):
    mail.folders = (("\\HasNoChildren", "INBOX"), ("\\All \\HasNoChildren", "[Gmail]/All Mail"))
    with pytest.raises(tools.SourceError, match="turn on Show in IMAP for All Mail and Trash"):
        gmail.rows(ACCT)
    assert mail.commands("LOGOUT"), "it signs out when it stops"


@pytest.mark.parametrize("word, message", [("EXAMINE", "Gmail refused opening [Gmail]/All Mail for me@example.com: busy"),
                                           ("SEARCH", "Gmail refused a search for me@example.com: busy"),
                                           ("FETCH", "Gmail refused reading messages for me@example.com: busy"),
                                           ("LIST", "Gmail refused listing its folders for me@example.com: busy")])
def test_a_command_gmail_refuses_stops_the_read_and_says_which(mail, word, message):
    mail.add(subject="Hi")
    mail.refuse[word] = "busy"
    with pytest.raises(tools.SourceError) as found:
        gmail.rows(ACCT)
    assert str(found.value) == message


def test_gmail_that_hangs_up_or_cant_be_reached_is_an_error(mail, monkeypatch):
    mail.add(subject="Hi")
    mail.hangup.add("SEARCH")
    with pytest.raises(tools.SourceError, match=f"Gmail stopped answering a search for {ACCT}"):
        gmail.rows(ACCT)
    mail.hangup = {"LOGIN"}
    with pytest.raises(tools.SourceError, match=f"Couldn't reach Gmail for {ACCT}"):
        gmail.rows(ACCT)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    monkeypatch.setattr(gmail_imap, "connect", lambda: imaplib.IMAP4("127.0.0.1", closed, timeout=5))
    with pytest.raises(tools.SourceError, match=f"Couldn't reach Gmail for {ACCT}"):
        gmail.rows(ACCT)


def test_gmail_connects_over_tls_to_imap_gmail_com(monkeypatch):
    seen = []
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **kw: seen.append((a, kw)))
    gmail_imap.connect()
    assert seen == [(("imap.gmail.com", 993), {"timeout": 60})]


def test_a_fetch_answer_parses_labels_flags_dates_and_bodies():
    data = [(b'1 (UID 7 X-GM-THRID 255 X-GM-MSGID 4095 X-GM-LABELS ("\\\\Inbox" "My \\"big\\" (label)" \\Starred) '
             b'FLAGS (\\Seen \\Flagged) INTERNALDATE " 2-Dec-2026 09:05:00 +0000" BODY[]<0> {5}', b"Hello"), b")",
            b'2 (UID 8 X-GM-MSGID 16 X-GM-LABELS () FLAGS ())', b"3 (FLAGS (\\Seen))", None]
    found = gmail_imap.parse_fetch(data)
    assert found[7] == {"msgid": 4095, "thrid": 255, "labels": {"\\Inbox", 'My "big" (label)', "\\Starred"},
                        "flags": {"\\Seen", "\\Flagged"}, "date": 1796202300000, "body": b"Hello"}
    assert found[8] == {"msgid": 16, "labels": set(), "flags": set()} and set(found) == {7, 8}
    assert gmail_imap.label_ids(found[7]) == {"INBOX", "STARRED"}
    assert gmail_imap.label_ids(found[8]) == {"UNREAD"}
    assert gmail_imap.label_ids({"labels": {"\\Trash"}, "flags": {"\\Seen"}}) == {"TRASH"}
    assert gmail_imap.label_ids({"labels": set(), "flags": {"\\Seen", "\\Flagged"}}) == {"STARRED"}


@pytest.mark.parametrize("omit", ["X-GM-THRID", "X-GM-MSGID", "INTERNALDATE"])
def test_an_answer_that_leaves_out_a_messages_ids_or_date_is_an_error(mail, omit):
    mail.add(subject="Hi").omit = (omit,)
    with pytest.raises(tools.SourceError, match=f"Gmail left out a message's ids or date for {ACCT}"):
        gmail.rows(ACCT)


def test_folders_are_found_by_their_special_use_flag_quoted_or_not():
    listed = [b'(\\HasNoChildren) "/" INBOX', b'(\\All \\HasNoChildren) "/" "[Gmail]/All \\"Mail\\""',
              b'(\\Trash) "/" Trash', b"* not a folder line", None]
    assert gmail_imap.folders(listed) == {"\\HasNoChildren": "INBOX", "\\All": '[Gmail]/All "Mail"', "\\Trash": "Trash"}


@pytest.mark.parametrize("word, message", [
    ("SEARCH", f"Gmail refused a search for {ACCT}: UID command error: BAD [b'Could not parse command']"),
    ("STORE", f"Gmail refused changing INBOX for {ACCT}: UID command error: BAD [b'Could not parse command']"),
])
def test_a_command_gmail_answers_bad_is_refused_and_says_so(mail, word, message):
    m = mail.add(subject="Hi")
    mail.bad[word] = "Could not parse command"
    with gmail_imap.Gmail(ACCT) as box:
        box.open(gmail_imap.ALL, write=True)
        with pytest.raises(gmail_imap.Refused if word == "STORE" else tools.SourceError) as found:
            box.search("ALL") if word == "SEARCH" else box.store([m.uid], "-", "INBOX")
    assert str(found.value) == message


def test_a_date_gmail_sends_that_cant_be_read_is_an_error():
    with pytest.raises(tools.SourceError, match="Gmail sent a date it can't read: 'yesterday'"):
        gmail_imap.parse_fetch([b'1 (UID 7 INTERNALDATE "yesterday")'])


def test_a_change_in_a_folder_opened_read_only_is_refused(mail):
    m = mail.add(subject="Hi")
    with gmail_imap.Gmail(ACCT) as box:
        box.open(gmail_imap.ALL)
        with pytest.raises(gmail_imap.Refused, match="READ-ONLY"):
            box.store([m.uid], "-", "INBOX")
    assert "\\Inbox" in m.labels


def test_uids_go_as_ranges_and_ids_must_be_gmails_hex_ids():
    assert gmail_imap.uid_set([9, 1, 2, 3, 7, 3]) == "1:3,7,9" and gmail_imap.uid_set([4]) == "4"
    assert gmail_imap.uid_set([]) == ""
    assert gmail_imap.any_of("X-GM-THRID", [1, 2, 3]) == ["OR", "X-GM-THRID", "1", "OR", "X-GM-THRID", "2",
                                                          "X-GM-THRID", "3"]
    assert gmail_imap.number("18c0a") == 0x18c0a
    for bad in ("t1", "--all", "", "18C0A", "1" * 17, None):
        with pytest.raises(tools.SourceError, match="isn't a Gmail id"):
            gmail_imap.number(bad)
    assert gmail_imap.text(imaplib.IMAP4.error(b"[ALERT] slow down")) == "[ALERT] slow down"
    assert gmail_imap.text(["a", b"b", None]) == "a b"


def test_many_messages_are_read_in_chunks(mail, monkeypatch):
    monkeypatch.setattr(gmail_imap, "CHUNK", 2)
    monkeypatch.setattr(gmail_imap, "ANY", 2)
    made = [mail.add(subject=f"Note {n}", seen=True) for n in range(5)]
    found = gmail.rows(ACCT)
    assert sorted(r["tid"] for r in found) == sorted(m.tid for m in made)
    assert len([c for c in mail.commands("FETCH") if "INTERNALDATE" in c]) == 6, "3 chunks for the inbox, 3 for threads"
    assert all(c.count("X-GM-THRID") <= 2 for c in mail.commands("SEARCH") if "X-GM-THRID" in c)


# ─── Google Calendar ─────────────────────────────────────────────────────────

UV = '''#!{python}
import os, sys
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
if not any(a.endswith("ical_today.py") for a in args):
    os.execv(os.path.join(here, "uv-other"), [os.path.join(here, "uv-other"), *args])
with open(os.path.join(here, "uv.log"), "a") as log:
    log.write(" ".join(args) + "\\n")
os.execv(sys.executable, [sys.executable, *args[args.index("python") + 1:]])
'''


@pytest.fixture
def pacific(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def calendar(wq, monkeypatch, pacific):
    """A fake `uv` that runs the iCal reader with this Python, the address in a fake Keychain, and a download that
    serves whatever the test puts in `served`. A fake `uv` already there answers everything else."""
    uv = wq.bin / "uv"
    if uv.exists():
        uv.rename(wq.bin / "uv-other")
    uv.write_text(UV.format(python=sys.executable))
    uv.chmod(0o755)
    kept = keychain_items(wq.bin) if (wq.bin / "security.items.json").exists() else {}
    fake_security(wq.bin, {**kept, (keychain.CALENDAR, ACCT): URL})
    served: dict = {}

    def download(url):
        served.setdefault("urls", []).append(url)
        if "error" in served:
            raise served["error"]
        return served["ics"]
    monkeypatch.setattr(gcal, "download", download)
    return served


def ics(*events: str) -> bytes:
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Google Inc//Google Calendar 70.9054//EN\r\n"
            "X-WR-TIMEZONE:America/Los_Angeles\r\n" + "".join(events) + "END:VCALENDAR\r\n").encode()


def event(uid: str, start: str, summary: str = "", *more: str) -> str:
    lines = [f"UID:{uid}", start, *([f"SUMMARY:{summary}"] if summary else []), *more]
    return "BEGIN:VEVENT\r\n" + "".join(line + "\r\n" for line in lines) + "END:VEVENT\r\n"


def eid(text: str) -> str:
    return "https://www.google.com/calendar/event?eid=" + base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def stamp(day: date, hour: int) -> str:
    return f"{day:%Y%m%d}T{hour:02d}0000"


def test_calendar_lists_todays_events_with_repeats_all_day_events_and_your_answers(calendar):
    today = date.today()
    tz = "TZID=America/Los_Angeles"
    calendar["ics"] = ics(
        event("standup@google.com", f"DTSTART;{tz}:{stamp(today - timedelta(days=7), 9)}", "Standup",
              f"DTEND;{tz}:{stamp(today - timedelta(days=7), 9)}", "RRULE:FREQ=DAILY",
              f"ATTENDEE;PARTSTAT=DECLINED:mailto:{ACCT.upper()}"),
        event("weekly@google.com", f"DTSTART;{tz}:{stamp(today - timedelta(days=7), 14)}", "Skipped today",
              "RRULE:FREQ=WEEKLY", f"EXDATE;{tz}:{stamp(today, 14)}"),
        event("moved@google.com", f"DTSTART;{tz}:{stamp(today - timedelta(days=1), 11)}", "Design sync", "RRULE:FREQ=DAILY"),
        event("moved@google.com", f"DTSTART;{tz}:{stamp(today, 16)}", "Design sync, later",
              f"RECURRENCE-ID;{tz}:{stamp(today, 11)}"),
        event("offsite@google.com", f"DTSTART;VALUE=DATE:{today - timedelta(days=1):%Y%m%d}", "Offsite",
              f"DTEND;VALUE=DATE:{today + timedelta(days=2):%Y%m%d}"),
        event("gone@google.com", f"DTSTART;{tz}:{stamp(today, 8)}", "Cancelled", "STATUS:CANCELLED"),
        event("invite-040000008200E00074C5B7101A82E008", f"DTSTART;{tz}:{stamp(today, 10)}", "",
              "ATTENDEE;PARTSTAT=ACCEPTED:mailto:me@example.com",
              "ATTENDEE;PARTSTAT=DECLINED:mailto:someone@else.example"),
        event("tomorrow@google.com", f"DTSTART;{tz}:{stamp(today + timedelta(days=1), 9)}", "Tomorrow"),
    )
    found = gcal.rows(ACCT)
    def utc(hour):
        return datetime.combine(today, clock(hour)).astimezone().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    assert found == [
        {"account": ACCT, "title": "Offsite", "when": "All day", "link": eid("offsite me@example.com"), "declined": False},
        {"account": ACCT, "title": "Standup", "when": "9:00 AM",
         "link": eid(f"standup_{utc(9)} me@example.com"), "declined": True},
        {"account": ACCT, "title": "(no title)", "when": "10:00 AM",
         "link": f"https://calendar.google.com/calendar/r/day/{today:%Y/%-m/%-d}?authuser={ACCT}", "declined": False},
        {"account": ACCT, "title": "Design sync, later", "when": "4:00 PM",
         "link": eid(f"moved_{utc(11)} me@example.com"), "declined": False},
    ]
    assert calendar["urls"] == [URL]


def test_calendar_runs_its_reader_with_pinned_libraries_and_never_puts_the_address_on_a_command_line(calendar, wq):
    calendar["ics"] = ics()
    assert gcal.rows(ACCT) == []
    [line] = calls(wq.bin, "uv")
    assert line.startswith("run --no-project --quiet --with icalendar==7.3.0 --with recurring-ical-events==3.8.2 python ")
    assert line.endswith(f"work_queue/ical_today.py {ACCT}") and "private-" not in line
    assert "private-" not in "\n".join(calls(wq.bin, "security"))


def test_the_calendar_reader_runs_with_the_libraries_ci_installs():
    workflow = (tools.REPO / ".github/workflows/quality.yml").read_text().split()
    assert workflow.count(gcal.ICALENDAR) == 2 and workflow.count(gcal.RECURRING) == 2


def test_the_calendar_link_shortens_gmail_and_group_addresses():
    start = {"DTSTART": type("D", (), {"dt": date(2026, 12, 2)})()}
    one = {**start, "UID": "e1@google.com"}
    assert ical_today.link(one, "me@gmail.com", set()) == eid("e1 me@m")
    assert ical_today.link(one, "team@group.calendar.google.com", set()) == eid("e1 team@g")
    assert ical_today.link(one, "me@corp.example", {"e1@google.com"}) == eid("e1_20261202 me@corp.example")


def test_a_day_with_more_than_50_events_shows_the_first_50(calendar):
    today = date.today()
    calendar["ics"] = ics(*(event(f"e{n}@google.com", f"DTSTART:{today:%Y%m%d}T{n // 6 + 8:02d}{n % 6 * 10:02d}00",
                                  f"Event {n:02d}") for n in range(60)))
    found = gcal.rows(ACCT)
    assert len(found) == 50 and [r["title"] for r in found] == [f"Event {n:02d}" for n in range(50)]


@pytest.mark.parametrize("error, message", [
    (urllib.error.HTTPError(URL, 404, "Not Found", {}, None),
     f"Google Calendar answered 404 for {ACCT}'s secret iCal address. If you reset it, copy the new one and run "
     f"bin/work-queue-setup.py link calendar --account {ACCT}"),
    (urllib.error.URLError(f"no route to {URL}"), f"Couldn't download {ACCT}'s calendar: no route to its secret address"),
    (TimeoutError("timed out"), f"Couldn't download {ACCT}'s calendar: timed out"),
])
def test_a_calendar_download_that_fails_says_why_without_the_secret_address(calendar, error, message):
    calendar["error"] = error
    with pytest.raises(tools.SourceError) as found:
        gcal.rows(ACCT)
    assert str(found.value) == message and "private-" not in str(found.value)


def test_a_calendar_with_no_address_or_an_unreadable_file_is_an_error(calendar, wq):
    fake_security(wq.bin)
    with pytest.raises(keychain.Missing, match=f"link calendar --account {ACCT}"):
        gcal.rows(ACCT)
    fake_security(wq.bin, {(keychain.CALENDAR, ACCT): URL})
    calendar["ics"] = b"<html>Sign in</html>"
    with pytest.raises(tools.SourceError, match="uv run --no-project failed"):
        gcal.rows(ACCT)


def test_a_reader_that_answers_in_another_shape_is_an_error(calendar, wq):
    (wq.bin / "uv").write_text(f"#!{sys.executable}\nprint('{{}}')\n")
    calendar["ics"] = ics()
    with pytest.raises(tools.SourceError, match=f"unexpected format for {ACCT}"):
        gcal.rows(ACCT)


def test_the_download_asks_google_for_the_address_with_a_timeout(monkeypatch):
    seen = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"BEGIN:VCALENDAR"

    def urlopen(request, timeout):
        seen.append((request.full_url, request.get_header("User-agent"), timeout))
        return Answer()
    monkeypatch.setattr(gcal.urllib.request, "urlopen", urlopen)
    assert gcal.download(URL) == b"BEGIN:VCALENDAR"
    assert seen == [(URL, "assistant-work-queue", 60)]


def test_the_reader_runs_as_a_script(wq, pacific, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["ical_today.py", ACCT])
    monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": type("B", (), {"read": lambda self: ics(
        event("x@google.com", f"DTSTART;VALUE=DATE:{date.today():%Y%m%d}", "Holiday"))})()})())
    runpy.run_path(str(tools.REPO / "work_queue" / "ical_today.py"), run_name="__main__")
    assert '"title": "Holiday"' in capsys.readouterr().out
