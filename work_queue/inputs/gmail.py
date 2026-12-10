"""Gmail inboxes, read over IMAP with each account's app password from your Keychain (work_queue/gmail_imap.py).

A refresh reads every inbox conversation plus unread mail outside the inbox,
and reuses a conversation from the last snapshot when its messages didn't
change. Rules sort each conversation by Gmail's own labels and headers:

- act       a person wrote to you in Primary, and it's unread or starred; or
            you sent the last message, such as a note you emailed yourself,
            read or not. Your addresses are this account, your other linked
            Gmail accounts, your Outlook address, and their +tag forms (and
            dotted forms on gmail.com)
- unsorted  other Primary mail from a person; it stays with you
- news      a mailing list (it has a List-Unsubscribe header)
- shop      an order, shipping, or receipt update
- note      an automated notice, a promotion, or a social notification
- unread    news, shop, or note mail that you never opened

Only news, shop, note, and unread can be approved for Trash.
"""
from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime
from email import message_from_bytes, policy
from email.message import Message
from email.policy import Compat32

from work_queue import config, gmail_imap, tools

DELETABLE = ("unread", "news", "shop", "note")
AUTOMATED = re.compile(r"(^|[._-])(no-?reply|do-?not-?reply|notifications?|alerts?|mailer-daemon|updates?)@")
SHOP = re.compile(r"\b(order|shipped|shipping|delivered|delivery|receipt|your purchase|refund)\b", re.I)
REASONS = {
    "act": "A person wrote to you, and you haven't opened it or you starred it.",
    "unsorted": "Mail from a person. It stays with you.",
    "self": "A note you emailed yourself. It stays with you until you act on it.",
    "sent": "You wrote last in this conversation. It stays with you.",
    "news": "A mailing list or newsletter.",
    "shop": "An order, shipping, or receipt update. The store keeps your order history.",
    "note": "An automated notice or a promotion. Nothing to reply to.",
}


SUBJECT = "BODY.PEEK[HEADER.FIELDS (SUBJECT)]"
# The most of one message a refresh reads: enough for its headers and the start of its text, not its attachments.
PEEK = 262144
LIMIT = 1000


class AsSent(Compat32):
    """compat32, except that a header comes back exactly as Gmail sent it, raw 8-bit bytes and all."""

    def header_fetch_parse(self, name, value):
        return value


AS_SENT = AsSent()
# A header name policy.default doesn't know reads as plain text: it decodes encoded words and raw UTF-8, and leaves
# addresses as they were written.
AS_TEXT = "x-work-queue-text"


def parsed(raw: bytes) -> Message:
    return message_from_bytes(raw, policy=AS_SENT)


def header(msg: Message, name: str) -> str:
    """A header's value as Gmail's web page shows it: unfolded, with encoded words and raw UTF-8 decoded."""
    value = msg.get(name)
    if value is None:
        return ""
    return str(policy.default.header_factory(AS_TEXT, re.sub(r"\r?\n(?=[ \t])", "", value)))


def part_text(part: Message) -> str:
    data = part.get_payload(decode=True) or b""
    try:
        return data.decode(part.get_content_charset() or "utf-8", "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def body_text(part: Message) -> str:
    """The first plain-text part, depth first; an HTML part, as text, when it comes first. Attachments don't count."""
    if part.get_content_disposition() == "attachment":
        return ""
    if part.get_content_type() == "text/plain" and (text := part_text(part)):
        return text
    for p in part.get_payload() if part.is_multipart() else []:
        if text := body_text(p):
            return text
    if part.get_content_type() == "text/html":
        h = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", "", part_text(part))
        return html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li)>", "\n", h)))
    return ""


def snapshot_path(account: str):
    return config.data_dir() / "work/gmail" / (hashlib.sha1(account.encode()).hexdigest()[:12] + ".json")


def search(box: gmail_imap.Gmail, query: str) -> list[int]:
    found = box.search(*gmail_imap.raw(query))
    if len(found) > LIMIT:
        raise tools.SourceError(f"{box.account}: more than {LIMIT} messages match {query!r}; archive some and refresh")
    return found


def threads(box: gmail_imap.Gmail, wanted: dict[str, tuple[list[str], bool]]) -> list[dict]:
    """Each conversation in wanted (its id: the message ids that brought it in, and whether it's outside the inbox),
    read whole from All Mail: its first message's subject and its last message's headers and text."""
    found = box.meta(box.thread_uids(wanted))
    by_thread: dict[str, list[int]] = {}
    for uid in sorted(found, key=lambda u: (found[u]["date"], u)):
        by_thread.setdefault(found[uid]["threadId"], []).append(uid)
    by_thread = {tid: uids for tid, uids in by_thread.items() if tid in wanted}
    firsts = box.fetch([uids[0] for uids in by_thread.values()], f"UID {SUBJECT}")
    lasts = box.fetch([uids[-1] for uids in by_thread.values()], f"UID BODY.PEEK[]<0.{PEEK}>")
    out = []
    for tid, uids in by_thread.items():
        first = parsed(firsts.get(uids[0], {}).get("body") or b"")
        last = parsed(lasts.get(uids[-1], {}).get("body") or b"")
        frm, unsubscribe = header(last, "from"), header(last, "list-unsubscribe")
        labels = set().union(*(found[u]["labels"] for u in uids))
        category = next((c[9:].title() for c in ("CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_UPDATES",
                                                 "CATEGORY_FORUMS") if c in labels), "Primary")
        msg_ids, archived = wanted[tid]
        out.append({
            "tid": tid, "msg_ids": msg_ids, "count": len(uids), "subject": header(first, "subject"), "from": frm,
            "addr": (re.search(r"<([^>]+)>", frm) or re.match(r"(\S*)", frm)).group(1).lower(),
            "to": header(last, "to"), "date": str(found[uids[-1]]["date"]), "labels": sorted(labels),
            "category": category, "body": re.sub(r"\n\s*\n+", "\n", body_text(last)).strip()[:4000],
            "archived": archived, "list": bool(unsubscribe),
            "unsub_url": next(iter(re.findall(r"<(https://[^>]+)>", unsubscribe)), "")
            if "one-click" in header(last, "list-unsubscribe-post").lower() else "",
        })
    return out


def fetch(account: str) -> list[dict]:
    with gmail_imap.Gmail(account) as box:
        box.open(gmail_imap.ALL)
        inbox, outside = search(box, "in:inbox"), search(box, "is:unread -in:inbox")
        meta = box.meta(inbox + outside)
        inbox = [meta[u] for u in inbox if u in meta]
        outside = [meta[u] for u in outside if u in meta]
        by_thread: dict[str, list[str]] = {}
        for m in inbox:
            by_thread.setdefault(m["threadId"], []).append(m["id"])
        archived = {m["threadId"] for m in outside if m["threadId"] not in by_thread}
        for m in outside:
            if m["threadId"] in archived:
                by_thread.setdefault(m["threadId"], []).append(m["id"])
        labels = {m["id"]: m["labels"] for m in inbox + outside}
        prev = {t["tid"]: t for t in config.read_json(snapshot_path(account), {}).get("threads", [])}
        kept = [{**prev[tid], "labels": sorted(set().union(*(labels[i] for i in ids)))}
                for tid, ids in by_thread.items()
                if tid in prev and sorted(prev[tid]["msg_ids"]) == sorted(ids) and prev[tid]["archived"] == (tid in archived)]
        reused = {t["tid"] for t in kept}
        fresh = threads(box, {tid: (ids, tid in archived) for tid, ids in by_thread.items() if tid not in reused})
    found = sorted(kept + fresh, key=lambda t: -int(t["date"]))
    config.write_json(snapshot_path(account), {"threads": found})
    return found


def base(addr: str) -> str:
    """An address as Gmail delivers it: lowercase, without a +tag, and without dots in a gmail.com name."""
    name, _, domain = addr.lower().partition("@")
    name = name.split("+")[0]
    if domain in ("gmail.com", "googlemail.com"):
        name, domain = name.replace(".", ""), "gmail.com"
    return f"{name}@{domain}"


def yours(account: str) -> set[str]:
    """Your addresses, as base() writes them: this account, your other linked Gmail accounts, and your Outlook
    address."""
    doc = config.load()
    linked = [*((doc.get("gmail") or {}).get("accounts") or []), (doc.get("outlook") or {}).get("address") or account]
    return {base(a) for a in [account, *linked]}


def group_of(t: dict, mine: set[str]) -> str:
    unread, a = "UNREAD" in t["labels"], t["addr"]
    if base(a) in mine:
        return "act"
    if t["list"]:
        group = "news"
    elif SHOP.search(t["subject"]):
        group = "shop"
    elif AUTOMATED.search(a) or t["category"] != "Primary":
        group = "note"
    else:
        return "act" if unread or "STARRED" in t["labels"] else "unsorted"
    return "unread" if unread else group


def day(ms) -> str:
    dt = datetime.fromtimestamp(int(ms) / 1000)
    return dt.strftime("%b %-d" if dt.year == datetime.now().year else "%b %-d, %Y")


def rows(account: str) -> list[dict]:
    out, mine = [], yours(account)
    for t in fetch(account):
        group = group_of(t, mine)
        if base(t["addr"]) in mine:
            to = {base(a) for a in re.findall(r"[\w.+'-]+@[\w.-]+", t["to"])}
            reason = REASONS["self"] if to and to <= mine else REASONS["sent"]
        else:
            reason = REASONS.get(group) or "You never opened it, and it doesn't need you."
        place = "all" if t["archived"] else "inbox"
        out.append({
            "key": "gmail:" + hashlib.sha1(f"{account}:{t['tid']}".encode()).hexdigest()[:12], "account": account,
            "tid": t["tid"], "archived": t["archived"], "msg_ids": t["msg_ids"], "group": group, "title": t["subject"] or "(no subject)", "reason": reason,
            "subject": t["subject"] or "(no subject)", "from": re.sub(r"\s*<[^>]+>", "", t["from"]).strip('" ') or t["addr"],
            "addr": t["addr"], "day": day(t["date"]), "unread": "UNREAD" in t["labels"], "to": [t["to"]] if t["to"] else [],
            "cc": [], "body": t["body"], "unsub_url": t["unsub_url"],
            "link": f"https://mail.google.com/mail/?authuser={account}#{place}/{t['tid']}",
        })
    return out
