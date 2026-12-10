"""sources.json drives the refresh, and every linked source lands on one generated page."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from fake_gmail import mail  # noqa: F401
from work_queue import config, keychain, page, refresh, triage
from work_queue.inputs import gmail, outlook
from work_queue_fakes import calls, fake_tool, wq  # noqa: F401
from test_work_queue_google import calendar, event, ics, pacific  # noqa: F401
from test_work_queue_inputs import ACCT, ENTRY, ME, NOW, TODAY, fake_slack, gmail_mail, outlook_fakes  # noqa: F401

PR = {"number": 7, "title": "Fix it", "url": "https://github.com/o/r/pull/7", "repository": {"nameWithOwner": "o/r"},
      "author": {"login": "ana"}, "createdAt": "2026-11-02T10:00:00Z", "isDraft": False}


OFFSITE = {"subject": "Offsite", "isAllDay": True, "isCancelled": False, "webLink": "https://outlook.office.com/calendar/1",
           "start": {"dateTime": "2026-11-18T00:00:00.0000000", "timeZone": "UTC"}, "responseStatus": {"response": "accepted"}}


def outlook_calendar(wq, answer):
    """Add a calendarView answer to the fake npx that outlook_fakes wrote."""
    fake_tool(wq.bin, "npx", [("calendarView", answer)] + json.loads((wq.bin / "npx.json").read_text()))


def every_tool(wq):
    fake_tool(wq.bin, "gh", [("search prs", [PR])])
    fake_tool(wq.bin, "npx", [("", {"exit": 1, "stderr": "should not run"})])
    fake_tool(wq.bin, "uv", [("", {"exit": 1, "stderr": "should not run"})])


def test_only_linked_sources_run(wq, mail):
    every_tool(wq)
    gmail_mail(mail)
    wq.sources({"github": {"skip_authors": []}, "gmail": {"accounts": [ACCT]}})
    status = {s["name"]: s for s in refresh.run(now=NOW)}
    assert {n: s["state"] for n, s in status.items()} == {
        "Slack": "off", "GitHub": "ok", "Gmail": "ok", "Calendar": "off", "Outlook": "off"}
    assert status["Slack"]["detail"] == "not linked. Run bin/work-queue-setup.py link slack"
    assert status["Gmail"]["detail"] == "read 8 items" and status["GitHub"]["detail"] == "read 1 item"
    assert calls(wq.bin, "npx") == [] and calls(wq.bin, "uv") == []
    assert len(calls(wq.bin, "gh")) == 1 and not any(keychain.CALENDAR in c for c in calls(wq.bin, "security"))
    html = refresh.site_path().read_text()
    assert 'data-key="https://github.com/o/r/pull/7"' in html and 'data-q-title="o/r#7: Fix it"' in html
    assert 'id="slack-saves"' not in html and 'id="email"' not in html and 'id="gmail-1"' in html
    assert 'id="ap-bar"' in html
    cands = json.loads(refresh.candidates_path().read_text())
    assert {c["kind"] for c in cands.values()} == {"gmail", "unsub"}
    assert json.loads(refresh.status_path().read_text())["error"] == ""

    wq.sources({"github": {"skip_authors": ["ana"]}})
    refresh.run(now=NOW)
    html = refresh.site_path().read_text()
    assert "o/r#7" not in html and 'id="gmail-1"' not in html and 'id="ap-bar"' not in html
    assert json.loads(refresh.candidates_path().read_text()) == {}


def standup(calendar):
    calendar["ics"] = ics(event("standup@google.com", f"DTSTART;VALUE=DATE:{datetime.now():%Y%m%d}", "Standup"))


def test_every_linked_source_renders_into_one_page(wq, mail, fake_slack, calendar, monkeypatch):
    fake_tool(wq.bin, "gh", [("search prs", [PR])])
    made = gmail_mail(mail)
    outlook_fakes(wq)
    outlook_calendar(wq, {"value": [OFFSITE]})
    standup(calendar)
    read_outlook = outlook.rows
    monkeypatch.setattr(outlook, "rows", lambda entry: read_outlook(entry, TODAY, lambda s: None))
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    wq.sources({"slack": ENTRY, "github": {}, "gmail": {"accounts": [ACCT]}, "calendar": {"accounts": [ACCT]},
                "outlook": {"address": ME}})
    status = refresh.run(transport=fake_slack._transport, now=NOW)
    assert all(s["state"] == "ok" for s in status), status
    assert {"name": "Outlook calendar", "state": "ok", "detail": "read 1 item"} in status
    html = refresh.site_path().read_text()
    today = html[html.index('id="calendar"'):]
    assert "2 events on your calendars today." in today
    assert today.index("All day · Standup") < today.index(f'href="{OFFSITE["webLink"]}"')
    assert f'All day · Offsite</a><span class="meta">{ME}</span>' in today
    for tab in ("open-list", "calendar", "mailbox", "slack-saves", "all"):
        assert f'data-t="{tab}"' in html
    mailbox = html[html.index('id="mailbox"'):html.index('id="slack-saves"')]
    for part in ("email", "gmail-1", "unsubscribe"):
        assert f'<details class="mb-sec" id="{part}"' in mailbox and f'data-t="{part}"' not in html, \
            "Outlook, each Gmail account, and Unsubscribe are parts of the one Email tab"
    for lane in ("<h3>Slack ", "<h3>Pull requests ", "<h3>Outlook ", f"<h3>Gmail: {ACCT} "):
        assert lane in html
    assert "All day · Standup" in html and "Can you review?" in html and "Weekly digest" in html
    assert 'data-group="unchecked"' in html and "Why the rules flagged it:" in html and "Saves that can't be read" in html
    assert 'data-group="clear"' not in html, "without the model's check, no quiet save is offered to clear"
    cands = json.loads(refresh.candidates_path().read_text())
    assert {c["kind"] for c in cands.values()} == {"gmail", "unsub", "mail"}
    assert [c["url"] for c in cands.values() if c["kind"] == "unsub"] == ["https://list.example/u?id=1"]
    threads = json.loads(refresh.emails_path().read_text())
    assert sorted(t["tid"] for t in threads.values()) == sorted(m.tid for n, m in made.items() if n != "t1b")
    assert {t["account"] for t in threads.values()} == {ACCT} and all(k.startswith("gmail:") for k in threads)
    unchecked = re.findall(r'<div class="ap-hrow" data-key="[^"]+"><div class="ap-text"><a href="([^"]+)"', html)
    assert len(unchecked) == 9 and all(link.startswith("https://acme.slack.com/archives/") for link in unchecked)


def test_a_failing_source_shows_its_error_and_the_rest_still_render(wq, monkeypatch):
    every_tool(wq)
    wq.sources({"github": {}, "outlook": {"address": ME}, "slack": ENTRY})
    status = {s["name"]: s for s in refresh.run(now=NOW)}
    assert status["Outlook"]["state"] == "error" and "should not run" in status["Outlook"]["detail"]
    assert status["Slack"]["detail"] == "Set SLACK_USER_TOKEN to a Slack user token (xoxp-)."
    assert status["GitHub"]["state"] == "ok"
    html = refresh.site_path().read_text()
    assert 'class="src-error"><b>Outlook</b>' in html and "o/r#7" in html
    error = json.loads(refresh.status_path().read_text())["error"]
    assert error.startswith("Slack: Set SLACK_USER_TOKEN") and "; Outlook: " in error


def test_a_failed_outlook_calendar_shows_its_own_error_and_calendar_false_turns_it_off(wq, calendar, monkeypatch):
    outlook_fakes(wq)
    outlook_calendar(wq, {"results": [{"statusCode": 403, "error": "Forbidden"}]})
    standup(calendar)
    read_outlook = outlook.rows
    monkeypatch.setattr(outlook, "rows", lambda entry: read_outlook(entry, TODAY, lambda s: None))
    wq.sources({"calendar": {"accounts": [ACCT]}, "outlook": {"address": ME}})
    status = {s["name"]: s for s in refresh.run(now=NOW)}
    assert status["Outlook calendar"] == {"name": "Outlook calendar", "state": "error",
                                          "detail": "Work IQ couldn't read /me/calendarView: Forbidden"}
    assert status["Outlook"]["state"] == "ok" and status["Calendar"]["detail"] == "read 1 item"
    html = refresh.site_path().read_text()
    assert 'class="src-error"><b>Outlook calendar</b>' in html
    assert "All day · Standup" in html and "Can you review?" in html
    assert json.loads(refresh.status_path().read_text())["error"] == \
        "Outlook calendar: Work IQ couldn't read /me/calendarView: Forbidden"

    outlook_calendar(wq, {"value": [OFFSITE]})
    wq.sources({"outlook": {"address": ME}})
    status = {s["name"]: s for s in refresh.run(now=NOW)}
    assert status["Calendar"]["state"] == "off" and status["Outlook calendar"]["detail"] == "read 1 item"
    assert "All day · Offsite" in refresh.site_path().read_text()

    wq.sources({"outlook": {"address": ME, "calendar": False}})
    asked = len([c for c in calls(wq.bin, "npx") if "calendarView" in c])
    names = [s["name"] for s in refresh.run(now=NOW)]
    assert "Outlook calendar" not in names and "Outlook" in names
    assert len([c for c in calls(wq.bin, "npx") if "calendarView" in c]) == asked
    assert 'id="calendar"' not in refresh.site_path().read_text()


OTHER, THIRD = "other@example.com", "third@example.com"


def unlinked(source: str, account: str) -> str:
    what = {"gmail": "Gmail app password", "calendar": "secret iCal address"}[source]
    return f"{account} has no {what} in your Keychain. Run bin/work-queue-setup.py link {source} --account {account}"


def test_an_unlinked_account_hides_no_other_accounts_mail_or_events(wq, mail, calendar):
    gmail_mail(mail)
    standup(calendar)
    wq.sources({"gmail": {"accounts": [OTHER, ACCT]}, "calendar": {"accounts": [ACCT, OTHER]}})
    status = {s["name"]: s for s in refresh.run(now=NOW)}
    assert status["Gmail"] == {"name": "Gmail", "state": "error",
                               "detail": f"read 8 items, but {unlinked('gmail', OTHER)}"}
    assert status["Calendar"] == {"name": "Calendar", "state": "error",
                                  "detail": f"read 1 item, but {unlinked('calendar', OTHER)}"}
    html = refresh.site_path().read_text()
    assert f"<h3>Gmail: {ACCT} " in html and f"<h3>Gmail: {OTHER} " not in html
    assert "Lunch?" in html and "All day · Standup" in html
    assert 'class="src-error"><b>Gmail</b>' in html and 'class="src-error"><b>Calendar</b>' in html
    assert {t["account"] for t in json.loads(refresh.emails_path().read_text()).values()} == {ACCT}
    assert json.loads(refresh.status_path().read_text())["error"] == (
        f"Gmail: read 8 items, but {unlinked('gmail', OTHER)}; Calendar: read 1 item, but {unlinked('calendar', OTHER)}")

    wq.sources({"gmail": {"accounts": [OTHER, THIRD]}})
    status = {s["name"]: s for s in refresh.run(now=NOW)}
    assert status["Gmail"] == {"name": "Gmail", "state": "error",
                               "detail": f"{unlinked('gmail', OTHER)}; {unlinked('gmail', THIRD)}"}
    assert "<h3>Gmail: " not in refresh.site_path().read_text()


def test_triage_counts_gmail_as_read_only_when_every_account_was_read(wq, mail):
    gmail_mail(mail)
    assert triage.read_sources(refresh.read_sources(config.load(), None, NOW)) == {"Gmail"}
    wq.sources({"gmail": {"accounts": [ACCT, OTHER]}})
    snap = refresh.read_sources(config.load(), None, NOW)
    assert set(snap["gmail"]) == {ACCT} and triage.read_sources(snap) == set()


def test_a_bug_in_one_accounts_reader_isnt_reported_as_that_account_failing(wq, mail, monkeypatch):
    gmail_mail(mail)
    read = gmail.rows
    monkeypatch.setattr(gmail, "rows", lambda account: read(account) if account == ACCT else {}["bug"])
    wq.sources({"gmail": {"accounts": [ACCT, OTHER]}})
    with pytest.raises(KeyError, match="bug"):
        refresh.run(now=NOW)


def test_an_unreadable_settings_file_stops_the_refresh_and_says_why(wq, capsys):
    wq.sources({})
    (wq.home / ".assistant/work-queue/sources.json").write_text("[1]")
    with pytest.raises(ValueError, match="isn't a JSON object"):
        refresh.run()
    assert json.loads(refresh.status_path().read_text())["error"].endswith("isn't a JSON object")
    assert refresh.main() == 1
    assert "Couldn't refresh:" in capsys.readouterr().err


def test_the_refresh_command_reports_each_source(wq, capsys):
    every_tool(wq)
    wq.sources({"github": {}})
    assert refresh.main() == 0
    out = capsys.readouterr().out
    assert "GitHub: ok — read 1 item" in out and "Gmail: off — not linked" in out
    wq.sources({"outlook": {"address": ME}})
    assert refresh.main() == 1


@pytest.mark.real_mode
def test_default_mode_never_refreshes(wq, capsys):
    assert refresh.main() == 1
    assert "Pro mode is off" in capsys.readouterr().out
    assert not refresh.site_path().exists()


def test_page_pieces_render_from_rows():
    gone = page.ctx_html({"error": "x"})
    assert "can't show this message anymore" in gone
    msgs = [{"who": "Ana", "ts": str(NOW - n * 60), "text": f"reply {n}"} for n in range(4)]
    many = page.ctx_html({"root": None, "msg": {"who": "Bo", "ts": str(NOW), "text": ""}, "after": msgs, "after_n": 6})
    assert "2 more replies in between" in many and "<i>(no text)</i>" in many and "cx-toggle" in many
    one = page.ctx_html({"root": None, "msg": {"who": "Bo", "ts": str(NOW), "text": "x"}, "after": msgs[:1], "after_n": 2})
    assert "1 more reply in between" in one and "cx-toggle" not in one
    mail = page.mail_ctx({"from": "Ana", "day": "Nov 2", "to": [f"p{n}" for n in range(6)], "cc": ["c"], "body": "b" * 300})
    assert "to p0, p1, p2, p3 and 2 more; cc c" in mail and "cx-toggle" in mail
    assert "· to" not in page.mail_ctx({"from": "Ana", "day": "Nov 2", "to": [], "cc": [], "body": "short"})
    assert "No sources are linked yet." in page.render({"status": [], "built": "now"})[0]
    assert "Nothing yet" in page.placeholder("Nothing yet") and "<script>" in page.placeholder("x")
    assert config.read_json(config.data_dir() / "missing.json", {"a": 1}) == {"a": 1}


def test_a_bug_in_a_source_reader_isnt_reported_as_that_source_failing(wq):
    wq.sources({"gmail": {}})
    with pytest.raises(KeyError, match="accounts"):
        refresh.run(now=NOW)


def test_one_item_reads_as_one_item(wq):
    every_tool(wq)
    wq.sources({"github": {}})
    assert {s["name"]: s["detail"] for s in refresh.run(now=NOW)}["GitHub"] == "read 1 item"


def test_the_page_carries_the_refresh_time_for_the_viewers_clock(wq):
    every_tool(wq)
    wq.sources({"github": {}})
    refresh.run(now=NOW)
    stamp = re.search(r'<span id="built" data-iso="([^"]+)">([^<]+)</span>', refresh.site_path().read_text())
    assert datetime.fromisoformat(stamp.group(1)).tzinfo is not None and stamp.group(2)
    assert abs(datetime.now(timezone.utc) - datetime.fromisoformat(stamp.group(1))) < timedelta(minutes=5)


def unsub_mail(key: str, addr: str, group: str, url: str = "") -> dict:
    return {"key": key, "account": "me@example.com", "msg_ids": [key], "group": group, "title": key, "subject": key,
            "reason": "r", "addr": addr, "from": addr.split("@")[0], "unsub_url": url, "day": "Nov 2", "to": [], "cc": [],
            "body": "b", "unread": False, "link": f"https://mail.google.com/mail/#inbox/{key}"}


def test_unsubscribe_offers_only_senders_whose_mail_can_all_go(wq):
    rows = [unsub_mail("x-kept", "x@shop.example", "act"), unsub_mail("x-old", "x@shop.example", "news", "https://shop.example/u"),
            unsub_mail("y-1", "y@news.example", "news", "mailto:u@news.example"),
            unsub_mail("y-2", "y@news.example", "note", "https://news.example/u"),
            unsub_mail("me", "me@example.com", "self", "https://example.com/u"),
            unsub_mail("z", "z@list.example", "shop")]
    html, cands = page.render({"built": "now", "status": [], "gmail": {"me@example.com": rows}})
    unsub = [c for c in cands.values() if c["kind"] == "unsub"]
    assert unsub == [{"kind": "unsub", "url": "https://news.example/u", "link": "https://mail.google.com/mail/#inbox/y-1"}]
    section = html[html.index('id="unsubscribe"'):]
    assert "y@news.example" in section and "2 of their emails can go" in section
    assert "x@shop.example" not in section and "me@example.com · me@example.com" not in section
    assert "1 senders support one-click unsubscribe" in section
