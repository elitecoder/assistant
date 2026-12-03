"""A fake Gmail IMAP server and a fake macOS `security` tool, for the Work queue tests.

FakeGmail listens on 127.0.0.1 and speaks the part of IMAP the Work queue uses, with Gmail's extensions: LOGIN, LIST,
SELECT and EXAMINE, and UID SEARCH, FETCH, STORE, and MOVE. Its mail lives in memory, in two folders: All Mail and
Trash. Like Gmail, it writes system labels such as \\Inbox unquoted, puts UID after a message's body, and refuses a
change in a folder opened read-only. Each Msg can refuse a change (`refuse`), answer OK and change nothing (`stuck`), or
leave items out of a FETCH answer (`omit`); the server can answer a command NO (`refuse`) or BAD (`bad`) or hang up on
it (`hangup`), and a restore from Trash can land outside the inbox (`restore_to_inbox`). `before` runs a function before a command, and `log` keeps every command, without the password.

`fake_security` writes a `security` that keeps items in a JSON file next to it, and logs only its arguments.
"""
from __future__ import annotations

import hashlib
import imaplib
import json
import re
import socketserver
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

import pytest

from work_queue import gmail_imap, keychain
from work_queue_fakes import wq  # noqa: F401

ACCT = "me@example.com"
PASSWORD = "abcdefghijklmnop"
ALL_MAIL, TRASH = "[Gmail]/All Mail", "[Gmail]/Trash"
TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|(\()|(\))|([^\s()"]+(?:\[[^\]]*\](?:<[^>]*>)?)?)')


@dataclass
class Msg:
    uid: int
    msgid: int
    thrid: int
    raw: bytes
    date: datetime
    labels: set = field(default_factory=set)
    flags: set = field(default_factory=set)
    categories: set = field(default_factory=set)
    folder: str = ALL_MAIL
    refuse: str = ""
    stuck: bool = False
    omit: tuple = ()

    @property
    def mid(self) -> str:
        return format(self.msgid, "x")

    @property
    def tid(self) -> str:
        return format(self.thrid, "x")


def message(subject="", frm="Ana Lee <ana@example.org>", to=ACCT, body="Hello", html="", **headers) -> bytes:
    msg = EmailMessage()
    for name, value in (("Subject", subject), ("From", frm), ("To", to), *headers.items()):
        if value:
            msg[name.replace("_", "-")] = value
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    return bytes(msg)


def words(text: str) -> list:
    """IMAP words as nested lists: quoted strings unquoted, parenthesized lists as lists."""
    stack: list[list] = [[]]
    for quoted, opened, closed, atom in TOKEN.findall(text):
        if opened:
            stack.append([])
        elif closed:
            done = stack.pop()
            stack[-1].append(done)
        elif atom:
            stack[-1].append(atom)
        else:
            stack[-1].append(re.sub(r"\\(.)", r"\1", quoted))
    return stack[0]


def imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class FakeGmail:
    def __init__(self, account=ACCT, password=PASSWORD):
        self.account, self.password = account, password
        self.messages: list[Msg] = []
        self.log: list[str] = []
        self.refuse: dict[str, str] = {}
        self.bad: dict[str, str] = {}
        self.hangup: set[str] = set()
        self.before: dict[str, object] = {}
        self.restore_to_inbox = True
        self.next_uid, self.next_id = 100, 0x18c0000000000000
        self.folders = (("\\HasNoChildren", "INBOX"), ("\\All \\HasNoChildren", ALL_MAIL),
                        ("\\HasNoChildren \\Trash", TRASH))
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), self.handler(), bind_and_activate=True)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def connect(self) -> imaplib.IMAP4:
        return imaplib.IMAP4("127.0.0.1", self.port, timeout=10)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def add(self, thread=None, *, inbox=True, seen=False, starred=False, category="", labels=(), trash=False,
            date=None, raw=None, mid="", tid="", **mail) -> Msg:
        """One message. `thread` is another Msg in the same conversation, or a new conversation when None. `mid` and
        `tid` set the message and conversation ids, in hex, as a page's rows name them."""
        self.next_uid += 1
        self.next_id += 0x1000
        msgid = int(mid, 16) if mid else self.next_id
        m = Msg(uid=self.next_uid, msgid=msgid, thrid=thread.thrid if thread else int(tid, 16) if tid else msgid,
                raw=raw if raw is not None else message(**mail),
                date=date or datetime(2026, 11, 1, 9, self.next_uid % 60, tzinfo=timezone.utc),
                labels={*(["\\Inbox"] if inbox else []), *labels}, flags={*(["\\Seen"] if seen else []),
                                                                         *(["\\Flagged"] if starred else [])},
                categories={category} if category else set(), folder=TRASH if trash else ALL_MAIL)
        self.messages.append(m)
        return m

    def commands(self, word: str) -> list[str]:
        return [c for c in self.log if c.split()[0] == word or c.split()[:2] == ["UID", word]]

    def handler(self):
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def setup(self):
                super().setup()
                self.folder, self.readonly = None, True

            def send(self, line: str | bytes):
                self.wfile.write(line if isinstance(line, bytes) else line.encode() + b"\r\n")

            def handle(self):
                self.send("* OK Gimap ready for requests")
                while line := self.rfile.readline():
                    tag, _, rest = line.decode().rstrip("\r\n").partition(" ")
                    command, _, args = rest.partition(" ")
                    command = command.upper()
                    if command == "UID":
                        word, _, args = args.partition(" ")
                        command = word.upper()
                    fake.log.append(f"LOGIN {args.split()[0]}" if command == "LOGIN"
                                    else rest if rest.upper().startswith("UID") else f"{command} {args}".strip())
                    if hook := fake.before.get(command):
                        hook()
                    if command in fake.hangup:
                        return
                    if command in fake.refuse:
                        self.send(f"{tag} NO {fake.refuse[command]}")
                        continue
                    if command in fake.bad:
                        self.send(f"{tag} BAD {fake.bad[command]}")
                        continue
                    answer = getattr(self, "do_" + command.lower(), None)
                    if answer is None:
                        self.send(f"{tag} BAD unknown command")
                        continue
                    done = answer(tag, args)
                    if done is False:
                        return

            def ok(self, tag, text="Success"):
                self.send(f"{tag} OK {text}")

            def do_capability(self, tag, args):
                self.send("* CAPABILITY IMAP4rev1 UNSELECT IDLE NAMESPACE QUOTA ID XLIST CHILDREN X-GM-EXT-1 UIDPLUS "
                          "MOVE SPECIAL-USE")
                self.ok(tag)

            def do_login(self, tag, args):
                user, password = words(args)
                if (user, password) != (fake.account, fake.password):
                    self.send(f"{tag} NO [AUTHENTICATIONFAILED] Invalid credentials (Failure)")
                else:
                    self.ok(tag, f"{user} authenticated (Success)")

            def do_logout(self, tag, args):
                self.send("* BYE LOGOUT Requested")
                self.ok(tag)
                return False

            def do_noop(self, tag, args):
                self.ok(tag)

            def do_list(self, tag, args):
                for flags, name in fake.folders:
                    self.send(f'* LIST ({flags}) "/" {imap_quote(name)}')
                self.ok(tag)

            def do_select(self, tag, args, readonly=False):
                name = words(args)[0]
                if name not in (ALL_MAIL, TRASH, "INBOX"):
                    self.send(f"{tag} NO [NONEXISTENT] Unknown Mailbox: {name}")
                    return
                self.folder, self.readonly = name, readonly
                self.send(f"* {len(self.here())} EXISTS")
                self.ok(tag, f"[{'READ-ONLY' if readonly else 'READ-WRITE'}] {name} selected. (Success)")

            def do_examine(self, tag, args):
                self.do_select(tag, args, readonly=True)

            def here(self) -> list[Msg]:
                if self.folder == "INBOX":
                    return [m for m in fake.messages if m.folder == ALL_MAIL and "\\Inbox" in m.labels]
                return [m for m in fake.messages if m.folder == self.folder]

            def seq(self, m: Msg) -> int:
                return self.here().index(m) + 1

            def in_set(self, spec: str) -> set[int]:
                out = set()
                for part in spec.split(","):
                    low, _, high = part.partition(":")
                    out |= set(range(int(low), int(high or low) + 1))
                return out

            def matches(self, m: Msg, query: str) -> bool:
                for term in query.split():
                    negate, term = term.startswith("-"), term.lstrip("-")
                    hit = {"in:inbox": "\\Inbox" in m.labels, "is:unread": "\\Seen" not in m.flags}.get(term)
                    if hit is None and term.startswith("category:"):
                        hit = term[9:] in m.categories
                    if hit is None:
                        raise ValueError(f"the fake can't search for {term}")
                    if hit == negate:
                        return False
                return True

            def criteria(self, items: list, m: Msg) -> tuple[bool, list]:
                key, rest = items[0].upper(), items[1:]
                if key == "OR":
                    left, rest = self.criteria(rest, m)
                    right, rest = self.criteria(rest, m)
                    return left or right, rest
                if key == "ALL":
                    return True, rest
                value, rest = rest[0], rest[1:]
                return {"UID": lambda: m.uid in self.in_set(value), "X-GM-RAW": lambda: self.matches(m, value),
                        "X-GM-THRID": lambda: m.thrid == int(value), "X-GM-MSGID": lambda: m.msgid == int(value)}[key](), rest

            def do_search(self, tag, args):
                found = []
                for m in self.here():
                    items, ok = words(args), True
                    while items and ok:
                        ok, items = self.criteria(items, m)
                    if ok:
                        found.append(str(m.uid))
                self.send("* SEARCH" + "".join(" " + u for u in found))
                self.ok(tag, "SEARCH completed (Success)")

            def do_fetch(self, tag, args):
                spec, _, items = args.partition(" ")
                for m in [m for m in self.here() if m.uid in self.in_set(spec)]:
                    head = []
                    if "X-GM-MSGID" in items:
                        head.append(f"X-GM-MSGID {m.msgid}")
                    if "X-GM-THRID" in items:
                        head.append(f"X-GM-THRID {m.thrid}")
                    if "X-GM-LABELS" in items:
                        head.append("X-GM-LABELS (" + " ".join(x if x.startswith("\\") else imap_quote(x)
                                                               for x in sorted(m.labels)) + ")")
                    if "FLAGS" in items:
                        head.append("FLAGS (" + " ".join(sorted(m.flags)) + ")")
                    if "INTERNALDATE" in items:
                        head.append(f'INTERNALDATE "{m.date:%d-%b-%Y %H:%M:%S %z}"')
                    body, name = None, ""
                    if "HEADER.FIELDS (SUBJECT)" in items:
                        name = "BODY[HEADER.FIELDS (SUBJECT)]"
                        found = re.search(rb"(?im)^subject:.*(?:\r?\n[ \t].*)*", m.raw.split(b"\n\n")[0])
                        body = (found.group(0) + b"\r\n" if found else b"") + b"\r\n"
                    elif peek := re.search(r"BODY\.PEEK\[\]<0\.(\d+)>", items):
                        name, body = "BODY[]<0>", m.raw[:int(peek.group(1))]
                    elif "BODY[" in items:
                        name, body = "BODY[]", m.raw
                    if body is not None and "BODY.PEEK[" not in items:
                        m.flags.add("\\Seen")  # Gmail marks a message read when you fetch it without PEEK
                    head = [h for h in head if h.split()[0] not in m.omit]
                    text = f"* {self.seq(m)} FETCH (" + " ".join(head)
                    if body is None:
                        self.send(f"{text} UID {m.uid})".replace("( ", "("))
                    else:
                        self.send(f"{text} {name} {{{len(body)}}}".replace("( ", "(").encode() + b"\r\n" + body
                                  + f" UID {m.uid})".encode() + b"\r\n")
                self.ok(tag, "FETCH completed (Success)")

            def chosen(self, tag, spec) -> list[Msg] | None:
                if self.readonly:
                    self.send(f"{tag} NO [READ-ONLY] The folder is open read-only")
                    return None
                found = [m for m in self.here() if m.uid in self.in_set(spec)]
                if refused := next((m.refuse for m in found if m.refuse), ""):
                    self.send(f"{tag} NO {refused}")
                    return None
                return [m for m in found if not m.stuck]

            def do_store(self, tag, args):
                spec, item, value = args.split(" ", 2)
                found = self.chosen(tag, spec)
                if found is None:
                    return
                names = set(words(value)[0])
                for m in found:
                    target = m.labels if "X-GM-LABELS" in item else m.flags
                    if item.startswith("+"):
                        target |= names
                    else:
                        target -= names
                    self.send(f"* {self.seq(m)} FETCH (UID {m.uid} X-GM-LABELS () FLAGS ())")
                self.ok(tag, "STORE completed (Success)")

            def do_move(self, tag, args):
                spec, _, where = args.partition(" ")
                where = words(where)[0]
                found = self.chosen(tag, spec)
                if found is None:
                    return
                for m in found:
                    fake.next_uid += 1
                    m.uid = fake.next_uid
                    if where == TRASH:
                        m.folder, m.labels = TRASH, m.labels - {"\\Inbox"}
                    else:
                        m.folder, m.labels = ALL_MAIL, m.labels | ({"\\Inbox"} if fake.restore_to_inbox else set())
                self.ok(tag, "MOVE completed (Success)")

        return Handler


SECURITY = '''#!{python}
import json, shlex, sys
from pathlib import Path
here = Path(__file__).resolve().parent
store = here / "security.items.json"
items = json.loads(store.read_text()) if store.exists() else {{}}
with open(here / "security.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")

def opt(args, name):
    return args[args.index(name) + 1] if name in args else None

def one(args):
    key = f"{{opt(args, '-s')}}|{{opt(args, '-a')}}"
    if args[0] == "add-generic-password":
        items[key] = opt(args, "-w")
        store.write_text(json.dumps(items))
        return 0
    if key not in items:
        sys.stderr.write("security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.\\n")
        return 44
    if args[0] == "delete-generic-password":
        del items[key]
        store.write_text(json.dumps(items))
        print("password has been deleted.")
        return 0
    print(items[key] if "-w" in args else 'keychain: "login.keychain-db"\\nclass: "genp"')
    return 0

if sys.argv[1:] == ["-i"]:
    for line in sys.stdin.read().splitlines():
        if line.strip():
            one(shlex.split(line))
    sys.exit(0)
sys.exit(one(sys.argv[1:]))
'''


def fake_security(bin_dir: Path, items: dict[tuple[str, str], str] | None = None) -> Path:
    """A fake `security` holding items, keyed by (service, account). Each call logs its arguments to security.log."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "security.items.json").write_text(json.dumps({f"{s}|{a}": v for (s, a), v in (items or {}).items()}))
    script = bin_dir / "security"
    script.write_text(SECURITY.format(python=sys.executable))
    script.chmod(0o755)
    return script


def hexid(name: str) -> str:
    """A Gmail-style hex id for a test's short name, such as id-g1."""
    return hashlib.sha1(name.encode()).hexdigest()[:15]


def serve_with(fake: FakeGmail) -> list[str]:
    """The command that runs the Work queue server in its own process, connecting to `fake` instead of Gmail."""
    return [sys.executable, "-c", "import imaplib, runpy; from work_queue import gmail_imap; "
            f"gmail_imap.connect = lambda: imaplib.IMAP4('127.0.0.1', {fake.port}, timeout=10); "
            "runpy.run_module('work_queue.server', run_name='__main__')"]


def keychain_items(bin_dir: Path) -> dict[tuple[str, str], str]:
    found = json.loads((bin_dir / "security.items.json").read_text())
    return {tuple(k.split("|", 1)): v for k, v in found.items()}


@pytest.fixture
def mail(wq, monkeypatch) -> FakeGmail:
    """A FakeGmail for ACCT, the app password in a fake Keychain, and Gmail linked in sources.json."""
    fake = FakeGmail()
    monkeypatch.setattr(gmail_imap, "connect", fake.connect)
    fake_security(wq.bin, {(keychain.GMAIL, ACCT): PASSWORD})
    wq.sources({"gmail": {"accounts": [ACCT]}})
    yield fake
    fake.stop()
