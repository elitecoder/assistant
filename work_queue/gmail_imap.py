"""Gmail over IMAP, signed in with the account's app password from your Keychain.

Gmail's IMAP extensions give each message the ids its web page uses: X-GM-MSGID and X-GM-THRID, written in hex, are
the message and conversation ids in a Gmail link, and X-GM-RAW searches with Gmail's own search words. Every read
opens its folder with EXAMINE and fetches with BODY.PEEK, so reading never marks mail read.

Labels come back with the names Gmail's API uses (INBOX, UNREAD, STARRED, TRASH, CATEGORY_PROMOTIONS, ...), so the
rest of the Work queue sorts and checks mail the way it always has.
"""
from __future__ import annotations

import contextlib
import imaplib
import re
from datetime import datetime

from work_queue import keychain, tools

HOST, PORT, TIMEOUT = "imap.gmail.com", 993, 60
ALL, TRASH = "\\All", "\\Trash"
SYSTEM = {"\\Inbox": "INBOX", "\\Starred": "STARRED", "\\Important": "IMPORTANT", "\\Sent": "SENT",
          "\\Draft": "DRAFT", "\\Trash": "TRASH", "\\Spam": "SPAM"}
CATEGORIES = ("promotions", "social", "updates", "forums")
CHUNK = 500
ANY = 50  # ids per OR search, which keeps each search line short
LISTED = re.compile(rb'\(([^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$')
START = re.compile(rb"\d+ \(")
UID = re.compile(rb"[( ]UID (\d+)")
NUMBER = {"msgid": re.compile(rb"X-GM-MSGID (\d+)"), "thrid": re.compile(rb"X-GM-THRID (\d+)")}
LABELS = re.compile(rb'X-GM-LABELS \(((?:"(?:[^"\\]|\\.)*"|[^()"])*)\)')
FLAGS = re.compile(rb"[( ]FLAGS \(([^)]*)\)")
WHEN = re.compile(rb'INTERNALDATE "([^"]+)"')
WORD = re.compile(rb'"((?:[^"\\]|\\.)*)"|([^\s"]+)')
HEX = re.compile(r"[0-9a-f]{1,16}")


class Refused(tools.SourceError):
    """Gmail answered a change with NO or BAD, so it made no change."""


class Lost(tools.SourceError):
    """The connection broke while a change was on its way, so Gmail may have made it."""


def connect() -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(HOST, PORT, timeout=TIMEOUT)


def text(value) -> str:
    """What Gmail said, as one line of plain text."""
    if isinstance(value, BaseException):
        value = value.args[0] if len(value.args) == 1 else str(value)
    if isinstance(value, list):
        value = b" ".join(v if isinstance(v, bytes) else str(v).encode() for v in value if v is not None)
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return tools.one_line(str(value), 200)


def quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def unquote(word: bytes) -> str:
    if word.startswith(b'"'):
        word = re.sub(rb"\\(.)", rb"\1", word[1:-1])
    return word.decode("utf-8", "replace")


def uid_set(uids) -> str:
    """UIDs as an IMAP set, with runs written as ranges: 1:3,7."""
    out, run = [], []
    for uid in sorted(set(uids)):
        if run and uid == run[-1] + 1:
            run.append(uid)
            continue
        if run:
            out.append(f"{run[0]}:{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [uid]
    if run:
        out.append(f"{run[0]}:{run[-1]}" if len(run) > 1 else str(run[0]))
    return ",".join(out)


def any_of(key: str, values) -> list[str]:
    """A search that matches any of values: OR key a OR key b key c."""
    values = list(values)
    words: list[str] = []
    for value in values[:-1]:
        words += ["OR", key, str(value)]
    return words + [key, str(values[-1])]


def number(gmail_id: str) -> int:
    """A Gmail message or conversation id, written in hex, as the number IMAP uses."""
    if not isinstance(gmail_id, str) or not HEX.fullmatch(gmail_id):
        raise tools.SourceError(f"{gmail_id!r} isn't a Gmail id")
    return int(gmail_id, 16)


def raw(query: str) -> list[str]:
    return ["X-GM-RAW", quote(query)]


def folders(listed) -> dict[str, str]:
    """The folder name for each special-use flag (\\All, \\Trash) in a LIST answer."""
    out = {}
    for line in listed:
        found = LISTED.match(line) if isinstance(line, bytes) else None
        if found:
            for flag in found.group(1).decode().split():
                out.setdefault(flag, unquote(found.group(2)))
    return out


def parse_fetch(data) -> dict[int, dict]:
    """Each message in a FETCH answer, by UID: msgid, thrid, labels, flags, date (ms), and body, for what it holds."""
    answers: list[list] = []
    for part in data:
        if isinstance(part, tuple):
            answers.append([part[0], part[1]])
        elif isinstance(part, bytes) and START.match(part):
            answers.append([part, None])
        elif isinstance(part, bytes) and answers:
            answers[-1][0] += part
    out: dict[int, dict] = {}
    for head, body in answers:
        uid = UID.search(head)
        if not uid:
            continue
        found = out.setdefault(int(uid.group(1)), {})
        for name, pattern in NUMBER.items():
            if number := pattern.search(head):
                found[name] = int(number.group(1))
        if labels := LABELS.search(head):
            found["labels"] = {(re.sub(rb"\\(.)", rb"\1", q) if q else a).decode("utf-8", "replace")
                               for q, a in WORD.findall(labels.group(1))}
        if flags := FLAGS.search(head):
            found["flags"] = set(flags.group(1).decode().split())
        if when := WHEN.search(head):
            try:
                found["date"] = int(datetime.strptime(when.group(1).decode().strip(), "%d-%b-%Y %H:%M:%S %z")
                                    .timestamp() * 1000)
            except ValueError as exc:
                raise tools.SourceError(f"Gmail sent a date it can't read: {when.group(1).decode()!r}") from exc
        if body is not None:
            found["body"] = body
    return out


def label_ids(found: dict) -> set[str]:
    """A message's labels with the names Gmail's API uses."""
    labels = {SYSTEM[label] for label in found.get("labels", ()) if label in SYSTEM}
    flags = found.get("flags", set())
    if "\\Seen" not in flags:
        labels.add("UNREAD")
    if "\\Flagged" in flags:
        labels.add("STARRED")
    return labels


class Gmail:
    """One signed-in IMAP connection to an account. Use it in a with block; it signs out at the end."""

    def __init__(self, account: str, password: str | None = None):
        self.account, self.password = account, password
        self.conn: imaplib.IMAP4 | None = None
        self.folders: dict[str, str] = {}

    def __enter__(self) -> Gmail:
        password = self.password or keychain.read(keychain.GMAIL, self.account)
        try:
            self.conn = connect()
        except OSError as exc:
            raise tools.SourceError(f"Couldn't reach Gmail for {self.account}: {text(exc)}") from exc
        try:
            self.signed_in(password)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def signed_in(self, password: str) -> None:
        try:
            self.conn.login(self.account, password)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise tools.SourceError(f"Couldn't reach Gmail for {self.account}: {text(exc)}") from exc
        except imaplib.IMAP4.error as exc:
            raise tools.SourceError(
                f"Gmail didn't accept the app password for {self.account} ({text(exc)}). Create a new app password, "
                f"then run {keychain.link_command(keychain.GMAIL, self.account)}") from exc
        self.folders = folders(self.run("listing its folders", self.conn.list))
        if ALL not in self.folders or TRASH not in self.folders:
            raise tools.SourceError(f"Gmail didn't list the All Mail and Trash folders for {self.account}. In Gmail's "
                                    "settings, under Labels, turn on Show in IMAP for All Mail and Trash")

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is None:
            return
        try:
            conn.logout()
        except (imaplib.IMAP4.error, OSError):
            with contextlib.suppress(OSError):
                conn.shutdown()

    def run(self, what: str, call, *args):
        """The data of an IMAP command that must answer OK. SourceError, saying what failed, otherwise."""
        try:
            typ, data = call(*args)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise tools.SourceError(f"Gmail stopped answering {what} for {self.account}: {text(exc)}") from exc
        except imaplib.IMAP4.error as exc:
            raise tools.SourceError(f"Gmail refused {what} for {self.account}: {text(exc)}") from exc
        if typ != "OK":
            raise tools.SourceError(f"Gmail refused {what} for {self.account}: {text(data)}")
        return data

    def change(self, what: str, *args) -> None:
        """A UID STORE or MOVE. Refused when Gmail said no, and Lost when the connection broke on the way."""
        try:
            typ, data = self.conn.uid(*args)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise Lost(f"Gmail stopped answering while {what} for {self.account}: {text(exc)}") from exc
        except imaplib.IMAP4.error as exc:
            raise Refused(f"Gmail refused {what} for {self.account}: {text(exc)}") from exc
        if typ != "OK":
            raise Refused(f"Gmail refused {what} for {self.account}: {text(data)}")

    def open(self, flag: str, write: bool = False) -> None:
        """Open All Mail or Trash: read-only (EXAMINE) unless write is set."""
        self.run(f"opening {self.folders[flag]}", self.conn.select, quote(self.folders[flag]), not write)

    def search(self, *criteria: str) -> list[int]:
        data = self.run("a search", self.conn.uid, "SEARCH", *criteria)
        return [int(n) for n in b" ".join(d for d in data if d).split()]

    def fetch(self, uids, items: str) -> dict[int, dict]:
        """The asked-for items of each message, by UID. Updates Gmail sends about other messages are left out."""
        uids, out = sorted(set(uids)), {}
        for n in range(0, len(uids), CHUNK):
            out.update(parse_fetch(self.run("reading messages", self.conn.uid, "FETCH", uid_set(uids[n:n + CHUNK]),
                                            f"({items})")))
        wanted = set(uids)
        return {uid: m for uid, m in out.items() if uid in wanted}

    def meta(self, uids) -> dict[int, dict]:
        """Each message's ids, date, and labels, with its Gmail category from one search per category."""
        found = self.fetch(uids, "UID X-GM-MSGID X-GM-THRID X-GM-LABELS FLAGS INTERNALDATE")
        if short := [uid for uid, m in found.items() if not {"msgid", "thrid", "date"} <= m.keys()]:
            raise tools.SourceError(f"Gmail left out a message's ids or date for {self.account} (UID {short[0]})")
        out = {uid: {"id": format(m["msgid"], "x"), "threadId": format(m["thrid"], "x"), "date": m["date"],
                     "labels": label_ids(m)} for uid, m in found.items()}
        listed = sorted(out)
        for n in range(0, len(listed), CHUNK):
            for category in CATEGORIES:
                for uid in self.search("UID", uid_set(listed[n:n + CHUNK]), *raw(f"category:{category}")):
                    if uid in out:
                        out[uid]["labels"].add(f"CATEGORY_{category.upper()}")
        return out

    def thread_uids(self, tids) -> list[int]:
        """Every message, in the open folder, in any of the conversations."""
        ids, out = [number(t) for t in tids], []
        for n in range(0, len(ids), ANY):
            out += self.search(*any_of("X-GM-THRID", ids[n:n + ANY]))
        return out

    def message_uids(self, mids) -> list[int]:
        """The messages, in the open folder, with any of the message ids."""
        ids, out = [number(m) for m in mids], []
        for n in range(0, len(ids), ANY):
            out += self.search(*any_of("X-GM-MSGID", ids[n:n + ANY]))
        return out

    def store(self, uids, sign: str, label: str) -> None:
        """Add (+) or remove (-) a label: INBOX through X-GM-LABELS, UNREAD by clearing or setting \\Seen."""
        if label == "UNREAD":
            item, value = ("-FLAGS" if sign == "+" else "+FLAGS"), "(\\Seen)"
        else:
            item, value = f"{sign}X-GM-LABELS", f"({next(k for k, v in SYSTEM.items() if v == label)})"
        self.change(f"changing {label}", "STORE", uid_set(uids), item, value)

    def move(self, uids, flag: str) -> None:
        """Move messages from the open folder to Trash (\\Trash) or back to the inbox ("INBOX")."""
        where = self.folders.get(flag, flag)
        self.change(f"moving mail to {where}", "MOVE", uid_set(uids), quote(where))

    def labels_by_id(self, mids) -> dict[str, set[str]]:
        """A fresh read of each message's labels, by message id. A message in Trash has TRASH; one Gmail no longer
        has anywhere is left out."""
        out: dict[str, set[str]] = {}
        self.open(TRASH)
        for m in self.fetch(self.message_uids(mids), "UID X-GM-MSGID").values():
            out[format(m["msgid"], "x")] = {"TRASH"}
        self.open(ALL)
        for m in self.meta(self.message_uids(mids)).values():
            out.setdefault(m["id"], m["labels"])
        return out
