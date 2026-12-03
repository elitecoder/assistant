#!/usr/bin/env python3
"""Link your own sources to the Work queue (a Pro mode feature).

    work-queue-setup.py status                 one line per source, without signing in to anything
    work-queue-setup.py link <source> [--account EMAIL ...] [--host HOST] [--repo OWNER/NAME ...]
    work-queue-setup.py unlink <source> [--account EMAIL ...]
                                               unlinking slack also deletes its browser profile and cookies
    work-queue-setup.py check                  run a read-only probe for each linked source
    work-queue-setup.py unlinked               print the sources you haven't linked, one per line
    work-queue-setup.py refresh                re-read the linked sources and rebuild the page

Sources: slack, gmail, calendar, outlook, github. Linking detects the tool,
runs a read-only probe, and saves the source in
~/.assistant/work-queue/sources.json. Nothing here prints or stores a secret:
tokens stay in your environment or in each tool's own sign-in store.

Gmail and Calendar ask for each account's secret without showing it as you
type: a Google app password for Gmail, and the calendar's secret address in
iCal format for Calendar. Each goes in your macOS Keychain, one item per
account, and only after a read-only probe works with it. Unlinking removes it.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO), str(REPO / "src")]
from assistant.slack_focus.client import http_transport  # noqa: E402

from work_queue import config, gmail_imap, keychain, refresh, tools  # noqa: E402
from work_queue.inputs import gcal, outlook, slack  # noqa: E402

LABELS = {"slack": "Slack", "gmail": "Gmail", "calendar": "Calendar", "outlook": "Outlook", "github": "GitHub"}
TOOLS = {"slack": ("uv",), "gmail": ("security",), "calendar": ("security", "uv"), "outlook": ("npx",),
         "github": ("gh",)}
INSTALL = {
    "uv": f"Install uv (https://docs.astral.sh/uv/), then run: uv run --no-project --with {tools.PLAYWRIGHT} python -m playwright install chromium",
    "security": "Gmail and Calendar keep their secrets in the macOS Keychain, so they work only on a Mac",
    "npx": "Install Node.js, which includes npx",
    "gh": "Install the GitHub CLI (https://cli.github.com/)",
}
SIGN_IN = {
    "slack": "Set SLACK_USER_TOKEN in ~/.zprofile (see the Slack focus list in docs/connectors.md), then run "
             "bin/work-queue-setup.py link slack and sign in to Slack in the window that opens",
    "gmail": "Create a Google app password (see docs/work-queue.md), then run "
             "bin/work-queue-setup.py link gmail --account you@gmail.com",
    "calendar": "Copy your calendar's secret address in iCal format (see docs/work-queue.md), then run "
                "bin/work-queue-setup.py link calendar --account you@gmail.com",
    "outlook": "Run npx -y @microsoft/workiq once and finish its Microsoft 365 sign-in, then bin/work-queue-setup.py link outlook",
    "github": "Run gh auth login, then bin/work-queue-setup.py link github",
}
SECRETS = {"gmail": keychain.GMAIL, "calendar": keychain.CALENDAR}
STEPS = {
    "gmail": ("To read {account} without a Google Cloud project, Gmail needs an app password:",
              "1. Turn on 2-Step Verification for {account}: https://myaccount.google.com/signinoptions/twosv",
              "2. Open https://myaccount.google.com/apppasswords, signed in as {account}.",
              "3. Type a name, such as Assistant Work queue, and select Create.",
              "4. Copy the 16-letter password that Google shows, and paste it below. It doesn't show as you type."),
    "calendar": ("To read {account}'s calendar without a Google Cloud project, Calendar needs its secret iCal address:",
                 "1. Open https://calendar.google.com/calendar/r/settings, signed in as {account}.",
                 "2. Under Settings for my calendars, select your own calendar (it has your name).",
                 "3. Select Integrate calendar, and copy Secret address in iCal format.",
                 "4. Paste it below. It doesn't show as you type. Anyone with it can read your calendar, so keep it "
                 "secret."),
}
PROMPT = {"gmail": "App password for {account}: ", "calendar": "Secret address in iCal format for {account}: "}
APP_PASSWORD = re.compile(r"[a-z]{16}")
ICAL = re.compile(r"https://calendar\.google\.com/calendar/ical/[^\s\"\\]+")
TRANSPORT = http_transport


class NeedsSignIn(tools.SourceError):
    pass


def clean_secret(name: str, typed: str) -> str:
    """The secret as the Keychain keeps it. ValueError, saying what was expected, when it isn't one."""
    if name == "gmail":
        found = "".join(typed.split()).lower()
        if not APP_PASSWORD.fullmatch(found):
            raise ValueError("that isn't an app password: Google shows 16 letters, like abcd efgh ijkl mnop")
        return found
    found = typed.strip()
    if not ICAL.fullmatch(found):
        raise ValueError("that isn't a secret iCal address: it starts with https://calendar.google.com/calendar/ical/")
    return found


def probe_gmail(account: str, password: str) -> None:
    with gmail_imap.Gmail(account, password) as box:
        box.open(gmail_imap.ALL)
        box.search(*gmail_imap.raw("in:inbox"))


def probe_calendar(account: str, url: str) -> None:
    gcal.today(account, gcal.calendar(account, url))


GOOGLE_PROBE = {"gmail": probe_gmail, "calendar": probe_calendar}


def detect_slack(args) -> dict:
    if shutil.which("uv") is None:
        raise tools.ToolMissing("uv isn't installed")
    token = os.environ.get("SLACK_USER_TOKEN", "")
    auth = TRANSPORT("auth.test", {}, token) if token else {"error": "SLACK_USER_TOKEN isn't set"}
    if not auth.get("ok"):
        raise NeedsSignIn(f"Slack didn't accept your user token ({auth.get('error', 'unknown error')})")
    entry = {"team_id": auth.get("enterprise_id") or auth["team_id"], "workspace_url": auth["url"].rstrip("/"),
             "close_after_days": 14}
    answer = tools.run_json(slack.browser("signin", entry, "--wait", "300"), timeout=420)
    if not answer.get("ok"):
        raise NeedsSignIn("no Slack session in the Work queue's browser window")
    return entry


def detect_outlook(args) -> dict:
    me = outlook.one("/me?$select=mail,userPrincipalName")
    return {"address": me.get("mail") or me["userPrincipalName"]}


def gh_user(host: str | None) -> None:
    tools.run(["gh", "api", "user", "--jq", ".login"], env={"GH_HOST": host} if host else None)


def detect_github(args) -> dict:
    gh_user(args.host)
    return {"skip_authors": [], **({"host": args.host} if args.host else {}), **({"repos": args.repo} if args.repo else {})}


def repo_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", value):
        raise argparse.ArgumentTypeError(f"{value!r} isn't a repository in OWNER/NAME form, like octo-org/hello-world")
    return value


def probe(name: str, entry: dict) -> None:
    """A read-only check that the saved source still answers."""
    if name == "slack":
        slack.later(entry)
    elif name == "outlook":
        outlook.one("/me?$select=mail")
    elif name == "github":
        gh_user(entry.get("host"))
    else:
        for account in entry["accounts"]:
            GOOGLE_PROBE[name](account, keychain.read(SECRETS[name], account))


DETECT = {"slack": detect_slack, "outlook": detect_outlook, "github": detect_github}


def describe(name: str, entry: dict) -> str:
    if name in ("gmail", "calendar"):
        return ", ".join(entry["accounts"])
    if name == "github":
        return entry.get("host", "github.com") + (f": {', '.join(entry['repos'])}" if entry.get("repos") else "")
    return {"slack": entry.get("workspace_url"), "outlook": entry.get("address")}[name]


def problem(name: str, exc: tools.SourceError) -> str:
    """One status line that says what's wrong and the exact fix."""
    if isinstance(exc, tools.ToolMissing):
        return f"{LABELS[name]}: tool missing. {INSTALL[missing_tool(name) or TOOLS[name][0]]}"
    if isinstance(exc, keychain.Missing):
        return f"{LABELS[name]}: {exc}"
    detail = " ".join(str(exc).split())
    return f"{LABELS[name]}: needs sign-in ({detail}). {SIGN_IN[name]}"


def missing_tool(name: str) -> str | None:
    """The first tool the source needs that isn't installed."""
    return next((tool for tool in TOOLS[name] if shutil.which(tool) is None), None)


def without_secret(name: str, entry: dict) -> list[str]:
    """The linked Google accounts that have no secret in the Keychain."""
    return [a for a in entry["accounts"] if not keychain.has(SECRETS[name], a)] if name in SECRETS else []


def status(doc: dict) -> int:
    for name in config.SOURCES:
        if name not in doc:
            print(f"{LABELS[name]}: not linked. Run bin/work-queue-setup.py link {name}")
        elif tool := missing_tool(name):
            print(f"{LABELS[name]}: tool missing. {INSTALL[tool]}")
        elif missing := without_secret(name, doc[name]):
            print(f"{LABELS[name]}: linked ({describe(name, doc[name])}), but "
                  + "; ".join(str(keychain.missing(SECRETS[name], a)) for a in missing))
        else:
            print(f"{LABELS[name]}: linked ({describe(name, doc[name])})")
    return 0


def link_google(doc: dict, args) -> int:
    """Ask for each account's secret without showing it, probe with it, then keep it in the Keychain."""
    name, saved = args.source, (doc.get(args.source) or {}).get("accounts") or []
    accounts = args.account or saved
    if not accounts:
        try:
            accounts = [input("Google account, such as you@gmail.com: ").strip()]
        except EOFError:
            accounts = []
    if not accounts or not all(accounts):
        print(f"{LABELS[name]}: no account given, so nothing changed. {SIGN_IN[name]}")
        return 1
    for account in accounts:
        print("\n".join(step.format(account=account) for step in STEPS[name]))
        try:
            secret = clean_secret(name, getpass.getpass(PROMPT[name].format(account=account)))
            GOOGLE_PROBE[name](account, secret)
            keychain.save(SECRETS[name], account, secret)
        except EOFError:
            print(f"{LABELS[name]}: nothing typed for {account}, so nothing changed")
            return 1
        except ValueError as exc:
            print(f"{LABELS[name]}: {account} isn't linked: {exc}")
            return 1
        except tools.SourceError as exc:
            print(problem(name, exc))
            return 1
        doc[name] = {"accounts": list(dict.fromkeys([*saved, account]))}
        saved = doc[name]["accounts"]
        config.save(doc)
        print(f"{LABELS[name]}: linked ({account})")
    return 0


def unlink(doc: dict, args) -> int:
    name, found = args.source, doc.get(args.source)
    if name in SECRETS and found is not None:
        gone = args.account or found.get("accounts") or []
        for account in gone:
            keychain.delete(SECRETS[name], account)
        left = [a for a in found.get("accounts") or [] if a not in gone]
        if left:
            doc[name] = {**found, "accounts": left}
            config.save(doc)
            print(f"{LABELS[name]}: unlinked {', '.join(gone)}, and removed {'its' if len(gone) == 1 else 'their'} "
                  f"{keychain.WHAT[SECRETS[name]]} from your Keychain. Still linked: {', '.join(left)}")
            return 0
    doc.pop(name, None)
    config.save(doc)
    print(f"{LABELS[name]}: {'unlinked' if found is not None else 'not linked'}")
    if name == "slack" and config.browser_profile().exists():
        shutil.rmtree(config.browser_profile())
        print("Slack: removed the Work queue's browser profile and its Slack cookies")
    return 0


def link(doc: dict, args) -> int:
    if args.source in SECRETS:
        return link_google(doc, args)
    try:
        entry = DETECT[args.source](args)
    except tools.SourceError as exc:
        print(problem(args.source, exc))
        return 1
    doc[args.source] = entry
    config.save(doc)
    print(f"{LABELS[args.source]}: linked ({describe(args.source, entry)})")
    return 0


def check(doc: dict) -> int:
    failed = 0
    for name in config.SOURCES:
        if name not in doc:
            print(f"{LABELS[name]}: not linked. Run bin/work-queue-setup.py link {name}")
            continue
        try:
            probe(name, doc[name])
        except tools.SourceError as exc:
            print(problem(name, exc))
            failed = 1
            continue
        print(f"{LABELS[name]}: linked ({describe(name, doc[name])})")
    return failed


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("status", "link", "unlink", "check", "unlinked", "refresh"))
    parser.add_argument("source", nargs="?", choices=config.SOURCES)
    parser.add_argument("--account", action="append",
                        help="a Google account for gmail or calendar, such as you@gmail.com; repeat for more")
    parser.add_argument("--host", help="a GitHub Enterprise host for github")
    parser.add_argument("--repo", action="append", type=repo_name,
                        help="list only pull requests in this OWNER/NAME repository for github; repeat for more")
    args = parser.parse_args(argv)
    if args.action in ("link", "unlink") and not args.source:
        parser.error(f"{args.action} needs a source: {', '.join(config.SOURCES)}")
    if args.action == "refresh":
        return refresh.main()
    try:
        doc = config.load()
    except ValueError as exc:
        print(f"Can't read the Work queue settings: {exc}", file=sys.stderr)
        return 2
    if args.action == "unlink":
        return unlink(doc, args)
    if args.action == "unlinked":
        print("\n".join(n for n in config.SOURCES if n not in doc))
        return 0
    if args.action == "link":
        return link(doc, args)
    return {"status": status, "check": check}[args.action](doc)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
