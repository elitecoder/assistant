"""Each Work queue source reads with your own sign-in, through a fake tool or a fake Gmail here, and sorts by rules."""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest

from assistant.slack_focus.client import Client
from work_queue import config, scrubber, tools, triage
from fake_gmail import mail  # noqa: F401
from work_queue.inputs import github, gmail, outlook, slack
from work_queue_fakes import calls, fake_tool, wq  # noqa: F401

NOW = 1_800_000_000.0
DAY = 86400.0
ENTRY = {"team_id": "E1", "workspace_url": "https://acme.slack.com/", "close_after_days": 14}


def ts(days_ago: float) -> str:
    return f"{NOW - days_ago * DAY:.6f}"


def msg(t: str, user: str, text: str, **extra) -> dict:
    return {"ts": t, "user": user, "text": text, **extra}


class FakeSlack:
    """Answers the read-only Web API calls the context step makes."""

    def __init__(self):
        self.channels = {"C1": {"name": "eng"}, "D1": {"is_im": True, "user": "U2"}, "G1": {"is_mpim": True}}
        self.threads: dict[tuple, list] = {}
        self.history: dict[str, list] = {"C1": [], "D1": [], "G1": []}

    def __call__(self, method, params, token):
        if method == "auth.test":
            return {"ok": True, "user_id": "U1", "url": "https://acme.slack.com/"}
        if method == "users.info":
            return {"ok": True, "user": {"real_name": {"U1": "Me", "U2": "Ana", "U3": "Bo"}[params["user"]]}}
        if method == "conversations.info":
            return {"ok": True, "channel": self.channels[params["channel"]]}
        if method == "conversations.replies":
            found = self.threads.get((params["channel"], params["ts"])) or [
                m for (cid, root), thread in self.threads.items() for m in thread
                if cid == params["channel"] and m["ts"] == params["ts"] and root != m["ts"]]
            return {"ok": True, "messages": found} if found else {"ok": False, "error": "thread_not_found"}
        found = [m for m in self.history[params["channel"]]
                 if float(m["ts"]) >= float(params.get("oldest", 0))
                 and (float(m["ts"]) <= float(params["latest"]) if params.get("inclusive") else
                      float(m["ts"]) < float(params.get("latest", 9e12)))]
        return {"ok": True, "messages": sorted(found, key=lambda m: -float(m["ts"]))[:params["limit"]]}


@pytest.fixture
def fake_slack(wq):
    fs = FakeSlack()
    saves = {}

    def save(cid, t):
        saves[f"{cid}:{t}"] = {"item_type": "message", "item_id": cid, "ts": t}

    # last: a channel thread where you wrote the last reply 30 days ago
    root = ts(40)
    fs.threads[("C1", root)] = [msg(root, "U2", "Can you look at the deploy?", reply_count=2, thread_ts=root),
                                msg(ts(35), "U3", "Bump", thread_ts=root), msg(ts(30), "U1", "Done, shipped.", thread_ts=root)]
    save("C1", root)
    # question and moved: you saved a reply inside a thread
    r2 = ts(50)
    fs.threads[("C1", r2)] = [msg(r2, "U2", "Plan for Q3\nsecond line", reply_count=3, thread_ts=r2),
                              msg(ts(49), "U3", "Draft is up", thread_ts=r2), msg(ts(48), "U1", "Looks good", thread_ts=r2),
                              msg(ts(45), "U2", "Who owns step 2?", thread_ts=r2)]
    save("C1", ts(49))
    r3 = ts(60)
    fs.threads[("C1", r3)] = [msg(r3, "U2", "Retro notes", reply_count=2, thread_ts=r3),
                              msg(ts(59), "U1", "Added mine", thread_ts=r3), msg(ts(58), "U3", "Thanks all", thread_ts=r3)]
    save("C1", r3)
    # fyi, stale, ownnote, open: single channel messages
    fs.history["C1"] += [msg(ts(20), "U2", "FYI the wiki moved"), msg(ts(21), "U2", "<@U1> can you approve?"),
                         msg(ts(22), "U1", "note to self: rotate keys"), msg(ts(3), "U2", "new ask"),
                         msg(ts(23), "", "deploy finished", username="deploybot")]
    for days in (20, 21, 22, 3, 23):
        save("C1", ts(days))
    # promise: a DM where your reply in the next two days promised something
    fs.history["D1"] += [msg(ts(30), "U2", "Could you send the numbers?"), msg(ts(29.5), "U1", "I'll send them Monday"),
                         msg(ts(25), "U2", "outside the window")]
    save("D1", ts(30))
    # promise in a group DM with no replies, and a message Slack can't show
    fs.history["G1"] += [msg(ts(40), "U1", "I will write it up")]
    save("G1", ts(40))
    save("G1", ts(41))
    items = list(saves.values()) + [{"item_type": "file", "item_id": "F1", "ts": "1"}]
    fake_tool(wq.bin, "uv", [("slack_browser.py list", {"ok": True, "items": items})])
    return Client("xoxp-test", fs)


def test_slack_rules_sort_every_later_save(fake_slack, wq):
    rows = {r["key"]: r for r in slack.rows(ENTRY, fake_slack, NOW)}
    group = {k: r["group"] for k, r in rows.items()}
    assert group == {
        f"C1:{ts(40)}": "last", f"C1:{ts(49)}": "question", f"C1:{ts(60)}": "moved",
        f"C1:{ts(20)}": "fyi", f"C1:{ts(21)}": "stale", f"C1:{ts(22)}": "ownnote", f"C1:{ts(3)}": "open",
        f"C1:{ts(23)}": "fyi", f"D1:{ts(30)}": "promise", f"G1:{ts(40)}": "promise", f"G1:{ts(41)}": "unread"}
    last = rows[f"C1:{ts(40)}"]
    assert last["title"] == "#eng: Can you look at the deploy?" and last["reason"].endswith("Quiet for 30 days.")
    assert last["link"] == f"https://acme.slack.com/archives/C1/p{ts(40).replace('.', '')}"
    reply = rows[f"C1:{ts(49)}"]
    assert reply["title"] == "#eng: Plan for Q3" and f"thread_ts={ts(50)}" in reply["link"]
    assert reply["ctx"]["root"]["text"].startswith("Plan for Q3") and reply["ctx"]["after_n"] == 2
    dm = rows[f"D1:{ts(30)}"]
    assert dm["where"] == "DM Ana" and [m["text"] for m in dm["ctx"]["after"]] == ["I'll send them Monday"]
    assert "Closing it drops the promise" in dm["reason"]
    assert rows[f"C1:{ts(23)}"]["who"] == "deploybot"
    assert rows[f"G1:{ts(41)}"]["title"] == "group DM: saved message" and rows[f"G1:{ts(41)}"]["reason"] == \
        "Slack can't show this message anymore"
    assert rows[f"C1:{ts(3)}"]["reason"] == "" and rows[f"C1:{ts(21)}"]["ctx"]["msg"]["to_me"]
    assert "--headless" in calls(wq.bin, "uv")[0] and "https://app.slack.com/client/E1/later" in calls(wq.bin, "uv")[0]
    assert "--api-url https://acme.slack.com/api/" in calls(wq.bin, "uv")[0]


def test_the_evidence_check_gets_each_saves_whole_thread(fake_slack, wq):
    rows = {r["key"]: r for r in slack.rows(ENTRY, fake_slack, NOW)}
    reply = rows[f"C1:{ts(49)}"]
    assert [(m["who"], m["text"], m["mine"], m["saved"]) for m in reply["thread"]] == [
        ("Ana", "Plan for Q3\nsecond line", False, False), ("Bo", "Draft is up", False, True),
        ("Me", "Looks good", True, False), ("Ana", "Who owns step 2?", False, False)]
    assert "thread" not in reply["ctx"], "the page's excerpt stays as it was"
    dm = rows[f"D1:{ts(30)}"]
    assert [(m["text"], m["mine"], m["saved"]) for m in dm["thread"]] == [
        ("Could you send the numbers?", False, True), ("I'll send them Monday", True, False)]
    assert [m["text"] for m in rows[f"C1:{ts(20)}"]["thread"]] == ["FYI the wiki moved"]
    assert rows[f"G1:{ts(41)}"]["thread"] == [], "a save Slack can't show has no thread"
    fs = FakeSlack()
    root = ts(40)
    fs.threads[("C1", root)] = [msg(root, "U2", "Can you look?", reply_count=6, thread_ts=root),
                                *(msg(ts(39 - n), "U1" if n % 2 else "U2", f"Reply {n} " + "x" * 1500, thread_ts=root)
                                  for n in range(6))]
    rec = slack.context(Client("xoxp-test", fs), "C1", root)
    assert len(rec["after"]) == 4 and len(rec["after"][-1]["text"]) == 900
    assert [m["text"][:7] for m in rec["thread"]] == ["Can you", *(f"Reply {n}" for n in range(6))]
    assert len(rec["thread"][-1]["text"]) == 1508 and [m["mine"] for m in rec["thread"]] == [
        False, False, True, False, True, False, True]


def test_a_thread_slack_gives_only_part_of_is_marked_cut(fake_slack, wq):
    rows = {r["key"]: r for r in slack.rows(ENTRY, fake_slack, NOW)}
    outside = {f"C1:{ts(n)}" for n in (20, 21, 22, 3, 23)} | {f"D1:{ts(30)}", f"G1:{ts(40)}"}
    assert {k: r["thread_cut"] for k, r in rows.items() if r["thread_cut"]} == dict.fromkeys(outside, "outside"), \
        "a message outside a thread, in a channel or a direct message, has no whole thread"
    fs = FakeSlack()
    root = ts(40)
    fs.threads[("C1", root)] = [msg(root, "U2", "<@U1> can you look?", reply_count=1, thread_ts=root),
                                msg(ts(39), "U3", "y" * (scrubber.SCRUB_MAX + 5), thread_ts=root)]
    fs.history["D1"] = [msg(ts(30), "U2", "Could you send the numbers?")]

    def more(method, params, token):
        found = fs(method, params, token)
        return {**found, "has_more": True} if method in ("conversations.replies", "conversations.history") else found
    rec = slack.context(Client("xoxp-test", fs), "C1", root)
    assert not rec["thread_cut"] and rec["thread"][0]["to_me"] and not rec["thread"][1]["to_me"]
    assert rec["thread"][1]["cut"] and len(rec["thread"][1]["text"]) == scrubber.SCRUB_MAX and not rec["thread"][0]["cut"], \
        "a message longer than the scrub reads is cut, so the check never reads a silently shortened one"
    assert slack.context(Client("xoxp-test", more), "C1", root)["thread_cut"] == "partial", "more replies than Slack gave"

    def lost(method, params, token):
        if method == "conversations.replies" and params["ts"] == root:
            return {"ok": False, "error": "thread_not_found"}
        return fs(method, params, token)
    assert not slack.context(Client("xoxp-test", fs), "C1", ts(39))["thread_cut"]
    assert slack.context(Client("xoxp-test", lost), "C1", ts(39))["thread_cut"] == "partial", "a thread Slack wouldn't show whole"
    named = ts(70)
    fs.threads[("C1", named)] = [msg(named, "U2", "Me, can you take step 2?", reply_count=3, thread_ts=named),
                                 msg(ts(69), "U3", "Bo will do it", thread_ts=named),
                                 msg(ts(68), "U3", "", thread_ts=named, files=[{"id": "F1"}]),
                                 msg(ts(67), "", "", thread_ts=named, username="ci",
                                     attachments=[{"title": "Build 12 passed", "fallback": "Build 12 passed on main"}])]
    thread = slack.context(Client("xoxp-test", fs), "C1", named)["thread"]
    assert [(m["to_me"], m["cut"]) for m in thread] == [(True, False), (False, False), (False, True), (False, False)], \
        "your first name marks a message to you, and a file with no text hides its words"
    assert thread[3]["text"] == "Build 12 passed\nBuild 12 passed on main", "an app's post reads as its attachment"


def test_the_check_reads_every_word_a_message_shows_or_marks_it_cut(wq):
    client = Client("xoxp-test", FakeSlack())
    client.me_name = "Sharma, Mukul"
    msgs = [msg("1.1", "U2", "fyi", attachments=[{"author_name": "Ana", "text": "Mukul, can you own the rollout by Friday?"}]),
            msg("1.2", "", "", username="jira", attachments=[{"pretext": "Assigned to you", "title": "FFP-12: Fix trim",
                                                              "fields": [{"title": "Assignee", "value": "Bo"}]}]),
            msg("1.3", "", "Q&amp;A &lt;release&gt;", username="approvals", blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": "<@U1> please approve the release"}},
                {"type": "rich_text", "elements": [{"type": "text", "text": "Q&A <release>"}]}]),
            msg("1.4", "U2", "see the doc", files=[{"id": "F1", "title": "Action items"}]),
            msg("1.5", "U2", "look", blocks=[{"type": "image", "image_url": "https://x.example/y.png", "alt_text": "chart"}]),
            msg("1.6", "U3", "Bo will do it"),
            msg("1.7", "U2", "see below", attachments=[{"blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "<@U1> please sign off"}}]}]),
            msg("1.8", "", "New message", username="workflow", blocks=[{"type": "rich_text", "elements": [
                {"type": "rich_text_section", "elements": [{"type": "user", "user_id": "U1"},
                                                           {"type": "text", "text": " can you approve it?"}]}]}]),
            msg("1.9", "U2", "here", blocks=[{"type": "file", "external_id": "x", "source": "remote"}]),
            msg("2.1", "U2", "screenshot", attachments=[{"image_url": "https://x.example/s.png"}])]
    out = slack.whole(client, msgs, "1.1")
    assert out[0]["text"] == "fyi\nAna\nMukul, can you own the rollout by Friday?", "a shared message's words are read"
    assert out[1]["text"] == "Assigned to you\nFFP-12: Fix trim\nAssignee: Bo", "an app card's words are read"
    assert out[2]["text"] == "Q&amp;A &lt;release&gt;\n@Me please approve the release", \
        "an app's blocks are read, but not rich text that repeats the text"
    assert out[6]["text"] == "see below\n@Me please sign off", "an attachment's blocks are read"
    assert out[7]["text"] == "New message\n@Me\n can you approve it?", "rich text that says more than the text is read"
    assert [m["to_me"] for m in out] == [True, False, True, False, False, False, True, True, False, False], \
        "your name in any order, or a mention in any block, marks it"
    assert [m["cut"] for m in out] == [False, False, False, True, True, False, False, False, True, True], \
        "a file, an image, a file block, or an attachment with no words can't be read"


def test_slack_question_needs_a_question_mark_or_a_mention(fake_slack):
    rec = {"after": [{"user": "U2", "text": "ping <@U1>", "ts": ts(30), "to_me": True}], "msg": {"user": "U2", "text": "x",
           "ts": ts(31), "to_me": False}, "me_after": True, "kind": "channel"}
    assert slack.classify(rec, "U1", NOW, 14)[0] == "question"
    assert slack.classify(rec, "U1", NOW, 31)[0] == "open"


def test_a_failed_later_list_stops_the_slack_read(wq):
    fake_tool(wq.bin, "uv", [("list", {"ok": False, "error": "Slack sign-in needed"})])
    with pytest.raises(tools.SourceError, match="Slack sign-in needed"):
        slack.later(ENTRY)
    fake_tool(wq.bin, "uv", [("list", {"ok": False})])
    with pytest.raises(tools.SourceError, match="Slack Later list failed"):
        slack.later(ENTRY)


# ─── Gmail ───────────────────────────────────────────────────────────────────

ACCT = "me@example.com"


def mime(*parts, kind="mixed", **headers) -> bytes:
    """A message whose body is the given parts, each (content type, text) or a nested list for a multipart."""
    def build(items, sub):
        msg = MIMEMultipart(sub)
        for item in items:
            if isinstance(item, list):
                msg.attach(build(item[1:], item[0]))
            elif item[0] == "image/png":
                msg.attach(MIMEImage(b"\x89PNG", "png"))
            elif item[0] == "attachment":
                attached = MIMEText(item[1], "plain")
                attached.add_header("Content-Disposition", "attachment", filename="notes.txt")
                msg.attach(attached)
            else:
                msg.attach(MIMEText(item[1], item[0].split("/")[1], "utf-8"))
        return msg
    msg = build(parts, kind)
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    return msg.as_bytes()


def gmail_mail(mail):
    """Eight conversations, one of them outside the inbox. Returns them by name, with t1's second message as t1b."""
    old = datetime(2020, 3, 4, 12, tzinfo=timezone.utc)
    t = {"t1": mail.add(subject="Lunch?", frm="Ana <ana@friends.com>", body="Are you free?\n\n\nThursday")}
    t["t1b"] = mail.add(t["t1"], inbox=False, subject="Re: Lunch?", frm="Ana <ana@friends.com>", body="Or Friday")
    t["t2"] = mail.add(seen=True, date=old, raw=mime(("image/png", ""), ("text/html", "<style>x{}</style><p>Look</p><br>here"),
                                                   Subject="Photos", From="Bo <bo@friends.com>", To=ACCT))
    t["t3"] = mail.add(seen=True, raw=mime(("attachment", "not this"), ["alternative", ["related", ("text/plain", "a link")]],
                                           Subject="Read later", From=f"Me <{ACCT}>", To=ACCT))
    t["t4"] = mail.add(seen=True, category="updates", raw=mime(
        ("text/html", "<div>Top stories</div>"), Subject="Weekly digest", From="News <news@list.example>", To=ACCT,
        List_Unsubscribe="<mailto:u@list.example>, <https://list.example/u?id=1>",
        List_Unsubscribe_Post="List-Unsubscribe=One-Click"))
    t["t5"] = mail.add(raw=mime(Subject="Your order has shipped", From="Shop <orders@shop.example>", To=ACCT))
    t["t6"] = mail.add(seen=True, starred=True, category="promotions", subject="Big sale", frm="Promo <list@promo.example>",
                       List_Unsubscribe="<https://promo.example/u>")
    t["t7"] = mail.add(seen=True, category="promotions", subject="Flash sale", frm="deals@promo.example")
    t["t9"] = mail.add(inbox=False, subject="=?utf-8?q?Your_alert_=E2=80=94_now?=", frm="Bot <alerts@bot.example>")
    return t


def test_gmail_rules_sort_each_conversation_and_build_trash_and_unsubscribe_data(mail):
    t = gmail_mail(mail)
    rows = {r["key"]: r for r in gmail.rows(ACCT)}
    by_name = {name: next(r for r in rows.values() if r["tid"] == m.tid) for name, m in t.items() if name != "t1b"}
    assert {n: r["group"] for n, r in by_name.items()} == {
        "t1": "act", "t2": "unsorted", "t3": "act", "t4": "news", "t5": "unread", "t6": "news", "t7": "note",
        "t9": "unread"}
    assert by_name["t3"]["reason"] == gmail.REASONS["self"], "a note you emailed yourself says so"
    assert by_name["t1"]["msg_ids"] == [t["t1"].mid] and by_name["t9"]["msg_ids"] == [t["t9"].mid]
    assert by_name["t1"]["body"] == "Or Friday", "the conversation shows its last message"
    assert by_name["t1"]["title"] == "Lunch?", "and its first message's subject"
    assert by_name["t1"]["from"] == "Ana" and by_name["t1"]["unread"] and by_name["t1"]["to"] == [ACCT]
    assert "Look" in by_name["t2"]["body"] and "x{}" not in by_name["t2"]["body"] and by_name["t2"]["day"] == "Mar 4, 2020"
    assert by_name["t3"]["body"] == "a link", "an attachment is never the body"
    assert by_name["t4"]["body"] == "Top stories"
    assert by_name["t4"]["unsub_url"] == "https://list.example/u?id=1" and by_name["t6"]["unsub_url"] == ""
    assert by_name["t5"]["body"] == "" and by_name["t5"]["reason"].startswith("You never opened it")
    assert by_name["t9"]["subject"] == "Your alert \u2014 now", "an encoded subject reads as Gmail shows it"
    for name, m in t.items():
        if name != "t1b":
            place = "all" if name == "t9" else "inbox"
            assert by_name[name]["link"] == f"https://mail.google.com/mail/?authuser={ACCT}#{place}/{m.tid}"
            assert by_name[name]["key"] == "gmail:" + hashlib.sha1(f"{ACCT}:{m.tid}".encode()).hexdigest()[:12]
    assert [n for n, r in by_name.items() if r["archived"]] == ["t9"], "only mail outside the inbox reads as archived"
    assert by_name["t7"]["from"] == "deals@promo.example" and by_name["t6"]["from"] == "Promo"


def test_a_note_you_emailed_yourself_stays_with_you_read_or_not(wq):
    for labels in ([], ["UNREAD"], ["UNREAD", "CATEGORY_UPDATES"]):
        note = {"labels": labels, "addr": ACCT.lower(), "list": "<https://list.example/u>", "subject": "Your order",
                "category": "Updates"}
        assert gmail.group_of(note, gmail.yours(ACCT)) == "act", labels
    assert gmail.group_of({**note, "addr": "news@list.example"}, gmail.yours(ACCT)) == "unread"
    assert "self" not in gmail.DELETABLE and "act" not in gmail.DELETABLE


def test_reading_gmail_changes_nothing_and_marks_nothing_read(mail):
    gmail_mail(mail)
    before = {m.uid: (set(m.labels), set(m.flags)) for m in mail.messages}
    gmail.rows(ACCT)
    assert {m.uid: (m.labels, m.flags) for m in mail.messages} == before
    assert not mail.commands("STORE") and not mail.commands("MOVE") and not mail.commands("SELECT")
    assert mail.commands("EXAMINE") == ['EXAMINE "[Gmail]/All Mail"']


def test_gmail_reuses_unchanged_conversations_and_refuses_a_truncated_read(mail, monkeypatch):
    t = gmail_mail(mail)
    gmail.rows(ACCT)
    reads = lambda: len([c for c in mail.commands("FETCH") if "BODY.PEEK[]" in c])  # noqa: E731
    assert reads() == 1
    gmail.rows(ACCT)
    assert reads() == 1, "nothing changed, so no conversation is read again"
    mail.add(t["t2"], subject="Re: Photos", body="Nice")
    found = {r["tid"]: r for r in gmail.rows(ACCT)}
    assert reads() == 2 and found[t["t2"].tid]["body"] == "Nice" and found[t["t2"].tid]["unread"]
    t["t1"].flags.add("\\Seen")
    assert not {r["tid"]: r for r in gmail.rows(ACCT)}[t["t1"].tid]["unread"], "a reused conversation gets fresh labels"
    assert reads() == 2
    monkeypatch.setattr(gmail, "LIMIT", 3)
    with pytest.raises(tools.SourceError, match="more than 3 messages match 'in:inbox'"):
        gmail.rows(ACCT)


def test_headers_in_raw_utf8_or_encoded_words_read_as_gmail_shows_them(mail):
    raw = ("Subject: Café réunion\r\nFrom: Jörg Müller <jorg@example.de>\r\n"
           "To: =?utf-8?q?Ana_L=C3=A9e?= <me@example.com>\r\nContent-Type: text/plain; charset=utf-8\r\n"
           "Content-Transfer-Encoding: 8bit\r\n\r\nÀ bientôt\r\n").encode()
    mail.add(raw=raw)
    [row] = gmail.rows(ACCT)
    assert (row["subject"], row["from"], row["addr"], row["to"], row["body"]) == (
        "Café réunion", "Jörg Müller", "jorg@example.de", ["Ana Lée <me@example.com>"], "À bientôt")


def test_mail_from_any_of_your_addresses_stays_with_you(mail):
    config.write_json(config.sources_path(), {"gmail": {"accounts": [ACCT, "other.me@gmail.com"]},
                                              "outlook": {"address": "Mukul@Corp.Example"}})
    alias = mail.add(subject="Your order shipped", frm="Me <me+todo@example.com>", to=ACCT)
    other = mail.add(subject="Refund the flight", frm="Me <OtherMe@gmail.com>", to=ACCT)
    work = mail.add(subject="Order the team lunch", frm="Me <mukul@corp.example>", to=ACCT)
    reply = mail.add(subject="Re: Lunch", frm=f"Me <{ACCT}>", to="Ana <ana@friends.com>")
    blind = mail.add(subject="Re: Plan", frm=f"Me <{ACCT}>", to="")
    stranger = mail.add(subject="Your order shipped", frm="Shop <me+todo@shop.example>", to=ACCT)
    rows = {r["tid"]: r for r in gmail.rows(ACCT)}
    assert [rows[m.tid]["group"] for m in (alias, other, work, reply, blind, stranger)] == ["act"] * 5 + ["unread"]
    assert rows[alias.tid]["reason"] == rows[other.tid]["reason"] == rows[work.tid]["reason"] == gmail.REASONS["self"]
    assert rows[reply.tid]["reason"] == rows[blind.tid]["reason"] == gmail.REASONS["sent"], \
        "mail you sent last to someone else, or to nobody you can see, isn't a note to yourself"
    assert gmail.base("O.Ther.Me+x@GoogleMail.com") == "otherme@gmail.com" and gmail.base("a.b+c@corp.com") == "a.b@corp.com"


def test_a_body_in_a_charset_python_doesnt_know_reads_as_utf8(mail):
    mail.add(raw=("Subject: Hi\r\nFrom: ana@friends.com\r\nContent-Type: text/plain; charset=x-made-up\r\n"
                  "Content-Transfer-Encoding: 8bit\r\n\r\nGrüße\r\n").encode())
    assert gmail.rows(ACCT)[0]["body"] == "Grüße"


def test_addresses_read_as_they_were_written(mail):
    shop = mail.add(subject="Receipt", frm="bob@shop.com <bob@shop.com>", to="Shop.com <me@example.com>")
    note = mail.add(subject="Groceries", frm=f"{ACCT} <{ACCT}>")
    rows = {r["tid"]: r for r in gmail.rows(ACCT)}
    assert (rows[shop.tid]["from"], rows[shop.tid]["addr"], rows[shop.tid]["to"]) == (
        "bob@shop.com", "bob@shop.com", ["Shop.com <me@example.com>"])
    assert rows[note.tid]["group"] == "act" and rows[note.tid]["addr"] == ACCT, "a note to yourself is still yours"


def test_a_long_message_is_read_only_up_to_its_first_256_kb(mail):
    big = mail.add(subject="Big", body="Start of the note\n" + "x" * 400000)
    row = gmail.rows(ACCT)[0]
    assert row["tid"] == big.tid and row["body"].startswith("Start of the note") and len(row["body"]) == 4000
    assert any(f"BODY.PEEK[]<0.{gmail.PEEK}>" in c for c in mail.commands("FETCH")) and gmail.PEEK == 262144


# ─── Outlook ─────────────────────────────────────────────────────────────────

ME = "me@corp.example"
TODAY = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)


def om(mid, subject, sender, to=(ME,), conv="c0", days=1, **extra):
    return {"id": mid, "subject": subject, "from": {"emailAddress": {"name": sender.split("@")[0], "address": sender}},
            "toRecipients": [{"emailAddress": {"name": t.split("@")[0], "address": t}} for t in to],
            "ccRecipients": [{"emailAddress": {"name": "Cy", "address": "cy@corp.example"}}],
            "receivedDateTime": (TODAY - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "conversationId": conv, "webLink": f"https://outlook.office.com/{mid}", "bodyPreview": "preview", **extra}


def outlook_fakes(wq, failing_body=False):
    filler = [om(f"f{n}", "Old note", "ana@corp.example", to=("x@corp.example",), days=90, isRead=True) for n in range(97)]
    inbox = [om("m1", "Can you review?", "ana@corp.example", conv="c1"),
             om("m2", "Re: plan", "bo@corp.example", conv="c2"),
             om("m3", "[repo] PR merged", "notifications@github.com"),
             om("m4", "Accepted: Sync", "ana@corp.example"),
             om("m5", "Newsletter", "news@corp.example", inferenceClassification="other"),
             om("m6", "Last quarter", "bo@corp.example", to=("x@corp.example",), days=60, isRead=True),
             om("m7", "Hi", "ana@corp.example", to=("x@corp.example",), isRead=False)] + filler
    body_ok = {"uniqueBody": {"contentType": "html", "content": "<p>Please&nbsp;review</p><br>  thanks"}}
    fake_tool(wq.bin, "npx", [
        ("receivedDateTime%20lt%20", {"value": inbox[100:]}),
        ("mailFolders/inbox/messages", {"value": inbox[:100]}),
        ("sentitems", {"value": [{"conversationId": "c2"}]}),
        ("-u /me/messages/m1?", json.dumps(body_ok) + "\n" + "\n".join(
            json.dumps({"body": {"contentType": "text", "content": f"text {n}"}}) for n in (2, 3, 4))),
        ("-u /me/messages/m5?", {"results": [{"statusCode": 200, "data": {"body": {"content": "five"}}},
                                             {"statusCode": 429, "error": "throttled"},
                                             {"statusCode": 200, "data": {}},
                                             {"statusCode": 200, "data": {"body": {"content": "f0"}}}]}),
        ("-u /me/messages/m6?", {"results": [{"statusCode": 429}]} if failing_body else
         {"results": [{"statusCode": 200, "data": {"body": {"content": "six"}}}]}),
        ("-u /me/messages/f", "\n".join(json.dumps({"body": {"content": "filler"}}) for _ in range(4))),
    ])
    return inbox


def test_outlook_rules_sort_the_inbox_and_retry_throttled_bodies(wq):
    outlook_fakes(wq)
    waits = []
    rows = {r["link"].rsplit("/", 1)[1]: r for r in outlook.rows({"address": ME}, TODAY, waits.append)}
    assert [rows[m]["group"] for m in ("m1", "m2", "m3", "m4", "m5", "m6", "m7")] == \
        ["act", "read", "gh", "cal", "bulk", "old", "read"]
    assert rows["m1"]["body"] == "Please review\nthanks" and rows["m2"]["body"] == "text 2"
    assert (rows["m5"]["body"], rows["m6"]["body"], rows["m7"]["body"], rows["f0"]["body"]) == ("five", "six", "preview", "f0")
    assert rows["m6"]["reason"].startswith("You've kept this since") and rows["m1"]["cc"] == ["Cy"]
    assert waits == [2]
    assert len(rows) == 104 and rows["m7"]["unread"]
    assert any("receivedDateTime%20lt%20" in c for c in calls(wq.bin, "npx"))
    assert any("sentDateTime%20ge%20" in c for c in calls(wq.bin, "npx"))


def test_outlook_reuses_bodies_and_fails_loudly(wq):
    outlook_fakes(wq)
    outlook.rows({"address": ME}, TODAY, lambda s: None)
    before = len([c for c in calls(wq.bin, "npx") if "/me/messages/" in c])
    outlook.rows({"address": ME}, TODAY, lambda s: None)
    assert len([c for c in calls(wq.bin, "npx") if "/me/messages/" in c]) == before
    (wq.data / "work/outlook.json").unlink()
    outlook_fakes(wq, failing_body=True)
    with pytest.raises(tools.SourceError, match="couldn't read 1 email bodies"):
        outlook.rows({"address": ME}, TODAY, lambda s: None)
    fake_tool(wq.bin, "npx", [("inbox", {"results": [{"statusCode": 403, "error": "Forbidden"}]})])
    with pytest.raises(tools.SourceError, match="Work IQ couldn't read /me/mailFolders/inbox/messages: Forbidden"):
        outlook.rows({"address": ME}, TODAY)
    fake_tool(wq.bin, "npx", [("inbox", '{"value": []}{"value": []}')])
    with pytest.raises(tools.SourceError, match="returned 2 answers for 1 requests"):
        outlook.rows({"address": ME}, TODAY)


# ─── GitHub and Calendar ─────────────────────────────────────────────────────

def test_github_lists_review_requests_and_skips_authors(wq):
    pr = {"number": 7, "title": "Fix it", "url": "https://github.com/o/r/pull/7", "repository": {"nameWithOwner": "o/r"},
          "author": {"login": "ana"}, "createdAt": "2026-11-02T10:00:00Z", "isDraft": True}
    fake_tool(wq.bin, "gh", [("search prs", [pr, {**pr, "number": 8, "author": {"login": "bot"}}])])
    rows = github.rows({"skip_authors": ["bot"]})
    assert rows == [{"key": pr["url"], "link": pr["url"], "draft": True, "title": "o/r#7: Fix it",
                     "meta": "Review requested · ana · opened Nov 2"}]
    assert "--review-requested=@me --state=open" in calls(wq.bin, "gh")[0]
    assert calls(wq.bin, "gh")[0] == f"search prs --review-requested=@me --state=open --limit 100 --json {github.FIELDS}"
    github.rows({"host": "ghe.example.com"})
    assert (wq.bin / "gh.env").read_text().splitlines() == ["", "ghe.example.com"]


def test_github_with_repos_searches_only_those_repos(wq):
    fake_tool(wq.bin, "gh", [("search prs", [])])
    assert github.rows({"repos": ["octo-org/hello-world", "octo-org/docs.js"]}) == []
    assert calls(wq.bin, "gh") == ["search prs --review-requested=@me --state=open --repo octo-org/hello-world "
                                   f"--repo octo-org/docs.js --limit 100 --json {github.FIELDS}"]


@pytest.fixture
def pacific(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def outlook_event(subject, start, **extra):
    return {"subject": subject, "start": {"dateTime": f"{start}.0000000", "timeZone": "UTC"}, "isAllDay": False,
            "isCancelled": False, "responseStatus": {"response": "accepted"}, **extra}


def test_outlook_calendar_lists_your_local_days_events(wq, pacific):
    fake_tool(wq.bin, "npx", [("calendarView", {"results": [{"statusCode": 200, "data": {"value": [
        outlook_event("Design review", "2026-11-18T17:30:00", responseStatus={"response": "declined"},
                      webLink="https://outlook.office.com/calendar/item/1"),
        outlook_event("Holiday", "2026-11-18T00:00:00", isAllDay=True),
        outlook_event("", "2026-11-18T23:00:00", responseStatus={"response": "notResponded"}),
        outlook_event("Gone", "2026-11-18T20:00:00", isCancelled=True)]}}]})])
    late_evening = datetime(2026, 11, 19, 6, 30, tzinfo=timezone.utc)
    assert outlook.events({"address": ME}, late_evening) == [
        {"account": ME, "title": "Design review", "when": "9:30 AM", "link": "https://outlook.office.com/calendar/item/1",
         "declined": True},
        {"account": ME, "title": "Holiday", "when": "All day", "link": "", "declined": False},
        {"account": ME, "title": "(no title)", "when": "3:00 PM", "link": "", "declined": False}]
    assert calls(wq.bin, "npx") == [
        "-y @microsoft/workiq fetch -u /me/calendarView?startDateTime=2026-11-18T08:00:00Z&endDateTime=2026-11-19T08:00:00Z"
        "&$select=subject,start,end,isAllDay,isCancelled,showAs,responseStatus,webLink&$orderby=start/dateTime&$top=200"]
    fake_tool(wq.bin, "npx", [("calendarView", {"results": [{"statusCode": 403, "error": "Forbidden"}]})])
    with pytest.raises(tools.SourceError, match="Work IQ couldn't read /me/calendarView: Forbidden"):
        outlook.events({"address": ME})


def test_tool_failures_say_what_failed(wq):
    with pytest.raises(tools.ToolMissing, match="gh isn't installed"):
        tools.run(["gh", "auth", "status"])
    fake_tool(wq.bin, "gh", [("auth", {"exit": 4, "stderr": "not logged in"})])
    with pytest.raises(tools.SourceError, match="gh auth status failed: not logged in"):
        tools.run(["gh", "auth", "status"])
    fake_tool(wq.bin, "gh", [("auth", "not json")])
    with pytest.raises(tools.SourceError, match="didn't return JSON"):
        tools.run_json(["gh", "auth", "status"])
    fake_tool(wq.bin, "slow", [])
    (wq.bin / "slow").write_text("#!/bin/sh\nsleep 5\n")
    with pytest.raises(tools.SourceError, match="didn't answer within 1 seconds"):
        tools.run(["slow"], timeout=1)


def test_a_slack_title_shows_as_written_and_the_model_gets_it_without_secrets(wq):
    fs = FakeSlack()
    fs.history["C1"].append(msg(ts(3), "U2", "x" * 80 + " ghp_" + "a" * 30))
    fake_tool(wq.bin, "uv", [("slack_browser.py list", {"ok": True, "items": [
        {"item_type": "message", "item_id": "C1", "ts": ts(3)}]})])
    row = slack.rows(ENTRY, Client("xoxp-test", fs), NOW)[0]
    assert row["title"] == "#eng: " + "x" * 80 + " ghp_" + "a" * 14 + "…", "the page shows the title as written"
    sent = triage.open_items({"slack": [row]})[0]["title"]
    assert sent == "#eng: " + "x" * 80 + " [removed]", "the model's copy loses the token before it's cut"


def test_a_long_tool_error_keeps_its_start_and_its_last_line():
    traceback = ("Traceback (most recent call last):\n" + "".join(f'  File "/x/mod{n}.py", line {n}, in f\n    call()\n'
                                                                   for n in range(20))
                 + "playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist at /x/chrome")
    flat = tools.one_line(traceback)
    assert "\n" not in flat and flat.startswith("Traceback (most recent call last): File")
    assert flat.endswith("playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist at /x/chrome")
    assert " … " in flat and len(flat) <= 300
    short = "Error: the client ID JSON is missing.\n  try again"
    assert tools.one_line(short) == "Error: the client ID JSON is missing. try again"


def test_a_long_last_line_keeps_only_its_last_150_characters():
    last = "".join(str(n % 10) for n in range(400))
    flat = tools.one_line("Error: the first sentence.\n" + "x " * 200 + "\n" + last)
    assert flat.startswith("Error: the first sentence. x x") and flat.endswith(" … " + last[-150:])
    assert len(flat) <= 300 and last[:-150] not in flat
