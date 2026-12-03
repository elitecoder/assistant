"""The Work queue's Google secrets in your macOS Keychain: one item per account, read and written with `security`.

Gmail keeps each account's app password, and Calendar keeps each account's secret iCal address. A secret never goes
on a command line, where `ps` could show it: saving one sends the command to `security -i` on its standard input,
and reading one takes it from the tool's output.
"""
from __future__ import annotations

import re
import subprocess

from work_queue import tools

GMAIL = "assistant-work-queue-gmail"
CALENDAR = "assistant-work-queue-gcal"
SOURCE = {GMAIL: "gmail", CALENDAR: "calendar"}
WHAT = {GMAIL: "Gmail app password", CALENDAR: "secret iCal address"}
NOT_FOUND = 44
TIMEOUT = 30
# What `security -i` can't take inside a quoted word, so neither a secret nor an account may hold it.
UNQUOTABLE = re.compile(r'["\\\s]')


class Missing(tools.SourceError):
    """The Keychain has no item for the account. The message names the command that adds one."""


def link_command(service: str, account: str) -> str:
    return f"bin/work-queue-setup.py link {SOURCE[service]} --account {account}"


def security(args: list[str], stdin: str = "") -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["security", *args], input=stdin, capture_output=True, text=True, timeout=TIMEOUT)
    except FileNotFoundError as exc:
        raise tools.ToolMissing("the macOS security tool isn't installed, so the Keychain can't be read") from exc
    except subprocess.TimeoutExpired as exc:
        raise tools.SourceError(f"The Keychain didn't answer within {TIMEOUT} seconds") from exc


def missing(service: str, account: str) -> Missing:
    return Missing(f"{account} has no {WHAT[service]} in your Keychain. Run {link_command(service, account)}")


def failed(r: subprocess.CompletedProcess, service: str, account: str) -> tools.SourceError:
    if r.returncode == NOT_FOUND:
        return missing(service, account)
    return tools.SourceError(f"The Keychain couldn't read the {WHAT[service]} for {account}: {tools.one_line(r.stderr)}")


def read(service: str, account: str) -> str:
    """The account's secret. Missing when there's no item, and SourceError when the Keychain can't be read."""
    r = security(["find-generic-password", "-s", service, "-a", account, "-w"])
    if r.returncode:
        raise failed(r, service, account)
    return r.stdout.rstrip("\n")


def has(service: str, account: str) -> bool:
    """Whether the account has an item, read without its secret."""
    r = security(["find-generic-password", "-s", service, "-a", account])
    if r.returncode and r.returncode != NOT_FOUND:
        raise failed(r, service, account)
    return r.returncode == 0


def save(service: str, account: str, secret: str) -> None:
    """Add or replace the account's item, then read it back. ValueError when the secret or account has a quote, a
    backslash, or a space; SourceError when the Keychain didn't keep it."""
    if UNQUOTABLE.search(secret) or UNQUOTABLE.search(account) or not secret or not account:
        raise ValueError("it has a quote, a backslash, or a space, or it's empty")
    r = security(["-i"], f'add-generic-password -U -s {service} -a "{account}" -w "{secret}"\n')
    try:
        kept = read(service, account)
    except tools.SourceError:
        kept = None
    if r.returncode or kept != secret:
        raise tools.SourceError(f"The Keychain didn't save the {WHAT[service]} for {account}")


def delete(service: str, account: str) -> bool:
    """Remove the account's item. False when there was none."""
    r = security(["delete-generic-password", "-s", service, "-a", account])
    if r.returncode and r.returncode != NOT_FOUND:
        raise tools.SourceError(f"The Keychain couldn't remove the {WHAT[service]} for {account}: "
                                f"{tools.one_line(r.stderr)}")
    return r.returncode == 0
