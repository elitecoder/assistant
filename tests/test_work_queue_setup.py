"""bin/work-queue-setup.py links, checks, and unlinks your own sources, against fake tools."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fake_gmail import ACCT, PASSWORD, fake_security, keychain_items, mail  # noqa: F401
from test_work_queue_google import URL, calendar, ics, pacific  # noqa: F401
from work_queue import keychain
from work_queue_fakes import calls, fake_tool, wq  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("work_queue_setup", REPO / "bin/work-queue-setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)



def typed(monkeypatch, *answers, prompts=None):
    """Answer each getpass prompt in turn, and keep the prompts."""
    left = list(answers)

    def ask(prompt):
        if prompts is not None:
            prompts.append(prompt)
        if not left:
            raise EOFError
        return left.pop(0)
    monkeypatch.setattr(setup.getpass, "getpass", ask)


def run(capsys, *argv) -> tuple[int, list[str]]:
    code = setup.main(list(argv))
    return code, capsys.readouterr().out.splitlines()


def test_status_says_what_each_source_needs_without_signing_in(wq, capsys):
    fake_security(wq.bin, {(keychain.GMAIL, "a@example.com"): PASSWORD, (keychain.CALENDAR, "a@example.com"): URL})
    fake_tool(wq.bin, "uv", [])
    wq.sources({"gmail": {"accounts": ["a@example.com"]}, "github": {"host": "ghe.example.com"},
                "calendar": {"accounts": ["a@example.com", "b@example.com", "c@example.com"]}})
    code, lines = run(capsys, "status")
    assert code == 0 and lines == [
        "Slack: not linked. Run bin/work-queue-setup.py link slack",
        "Gmail: linked (a@example.com)",
        "Calendar: linked (a@example.com, b@example.com, c@example.com), but b@example.com has no secret iCal address in "
        "your Keychain. Run bin/work-queue-setup.py link calendar --account b@example.com; c@example.com has no secret "
        "iCal address in your Keychain. Run bin/work-queue-setup.py link calendar --account c@example.com",
        "Outlook: not linked. Run bin/work-queue-setup.py link outlook",
        "GitHub: tool missing. Install the GitHub CLI (https://cli.github.com/)"]
    assert calls(wq.bin, "uv") == [] and all(" -w" not in c for c in calls(wq.bin, "security")), "no secret is read"
    (wq.bin / "security").unlink()
    assert run(capsys, "status")[1][1] == ("Gmail: tool missing. Gmail and Calendar keep their secrets in the macOS "
                                           "Keychain, so they work only on a Mac")


def test_link_gmail_asks_for_each_app_password_probes_it_then_keeps_it_in_the_keychain(wq, mail, capsys, monkeypatch):
    fake_security(wq.bin)
    wq.sources({})
    prompts = []
    typed(monkeypatch, "ABCD efgh ijkl mnop", prompts=prompts)
    code, lines = run(capsys, "link", "gmail", "--account", ACCT)
    assert code == 0 and lines[-1] == f"Gmail: linked ({ACCT})"
    assert lines[1] == f"1. Turn on 2-Step Verification for {ACCT}: https://myaccount.google.com/signinoptions/twosv"
    assert "https://myaccount.google.com/apppasswords" in lines[2] and len(lines) == 6
    assert prompts == [f"App password for {ACCT}: "]
    assert keychain_items(wq.bin) == {(keychain.GMAIL, ACCT): PASSWORD}
    assert wq.saved_sources() == {"gmail": {"accounts": [ACCT]}}
    assert mail.commands("EXAMINE") and not mail.commands("STORE") and not mail.commands("SELECT")
    assert PASSWORD not in "\n".join(lines + calls(wq.bin, "security")) + json.dumps(wq.saved_sources())


def test_linking_another_account_keeps_the_first_and_with_no_account_links_the_saved_ones(wq, mail, capsys, monkeypatch):
    fake_security(wq.bin)
    wq.sources({"gmail": {"accounts": ["old@example.com"]}})
    typed(monkeypatch, PASSWORD)
    assert run(capsys, "link", "gmail", "--account", ACCT)[1][-1] == f"Gmail: linked ({ACCT})"
    assert wq.saved_sources() == {"gmail": {"accounts": ["old@example.com", ACCT]}}
    wq.sources({"gmail": {"accounts": [ACCT]}})
    typed(monkeypatch, PASSWORD)
    assert run(capsys, "link", "gmail")[1][-1] == f"Gmail: linked ({ACCT})", "the saved account, linked again"
    wq.sources({})
    monkeypatch.setattr("builtins.input", lambda prompt: ACCT)
    typed(monkeypatch, PASSWORD)
    assert run(capsys, "link", "gmail")[1][-1] == f"Gmail: linked ({ACCT})", "with nothing saved it asks for the account"


@pytest.mark.parametrize("answers, message", [
    (["not-a-password"], "Gmail: me@example.com isn't linked: that isn't an app password: Google shows 16 letters, "
                         "like abcd efgh ijkl mnop"),
    (["wrongwrongwrongw"], "Gmail: needs sign-in (Gmail didn't accept the app password for me@example.com "
                           "([AUTHENTICATIONFAILED] Invalid credentials (Failure)). Create a new app password, then run "
                           "bin/work-queue-setup.py link gmail --account me@example.com)."),
    ([], "Gmail: nothing typed for me@example.com, so nothing changed"),
])
def test_a_gmail_link_that_fails_keeps_nothing(wq, mail, capsys, monkeypatch, answers, message):
    fake_security(wq.bin)
    wq.sources({})
    typed(monkeypatch, *answers)
    code, lines = run(capsys, "link", "gmail", "--account", ACCT)
    assert code == 1 and lines[-1].startswith(message)
    assert keychain_items(wq.bin) == {} and wq.saved_sources() == {}
    assert "wrongwrong" not in "\n".join(lines + calls(wq.bin, "security"))


def test_a_link_with_no_account_given_changes_nothing(wq, capsys, monkeypatch):
    fake_security(wq.bin)
    for answer in ("", EOFError):
        def ask(prompt, answer=answer):
            if answer is EOFError:
                raise EOFError
            return answer
        monkeypatch.setattr("builtins.input", ask)
        code, lines = run(capsys, "link", "calendar")
        assert code == 1 and lines == ["Calendar: no account given, so nothing changed. "
                                       f"{setup.SIGN_IN['calendar']}"]
    assert not (wq.home / ".assistant/work-queue/sources.json").exists()


def test_link_calendar_asks_for_the_secret_ical_address_and_probes_it(wq, calendar, capsys, monkeypatch):
    fake_security(wq.bin)
    calendar["ics"] = ics()
    typed(monkeypatch, "  " + URL + "\n")
    code, lines = run(capsys, "link", "calendar", "--account", ACCT)
    assert code == 0 and lines[-1] == f"Calendar: linked ({ACCT})"
    assert "Secret address in iCal format" in lines[3]
    assert keychain_items(wq.bin) == {(keychain.CALENDAR, ACCT): URL} and calendar["urls"] == [URL]
    assert "private-" not in "\n".join(lines + calls(wq.bin, "security") + calls(wq.bin, "uv"))
    typed(monkeypatch, "https://evil.example/calendar.ics")
    code, lines = run(capsys, "link", "calendar", "--account", "b@example.com")
    assert code == 1 and lines[-1] == ("Calendar: b@example.com isn't linked: that isn't a secret iCal address: it starts "
                                       "with https://calendar.google.com/calendar/ical/")
    assert wq.saved_sources() == {"calendar": {"accounts": [ACCT]}} and calendar["urls"] == [URL]


def test_unlinking_one_google_account_removes_its_secret_and_keeps_the_others(wq, capsys):
    fake_security(wq.bin, {(keychain.GMAIL, "a@example.com"): PASSWORD, (keychain.GMAIL, "b@example.com"): PASSWORD,
                           (keychain.CALENDAR, "a@example.com"): URL})
    wq.sources({"gmail": {"accounts": ["a@example.com", "b@example.com"]}, "calendar": {"accounts": ["a@example.com"]}})
    assert run(capsys, "unlink", "gmail", "--account", "a@example.com") == (0, [
        "Gmail: unlinked a@example.com, and removed its Gmail app password from your Keychain. Still linked: b@example.com"])
    assert keychain_items(wq.bin) == {(keychain.GMAIL, "b@example.com"): PASSWORD,
                                      (keychain.CALENDAR, "a@example.com"): URL}
    assert run(capsys, "unlink", "gmail") == (0, ["Gmail: unlinked"])
    assert run(capsys, "unlink", "calendar") == (0, ["Calendar: unlinked"])
    assert keychain_items(wq.bin) == {} and wq.saved_sources() == {}


def test_a_failed_link_prints_the_fix_and_saves_nothing(wq, capsys):
    fake_tool(wq.bin, "gh", [("api user", {"exit": 1, "stderr": "not logged in"})])
    code, lines = run(capsys, "link", "github")
    assert code == 1 and lines[0].startswith("GitHub: needs sign-in (gh api user failed: not logged in). Run gh auth login")
    assert not (wq.home / ".assistant/work-queue/sources.json").exists()


def test_a_tools_long_error_keeps_its_first_sentence_on_one_line(wq, capsys):
    error = "Error: the token is missing.\n" + "\n".join(f"  detail line {n}" for n in range(60))
    assert len(error) > 600
    fake_tool(wq.bin, "gh", [("api user", {"exit": 1, "stderr": error})])
    code, lines = run(capsys, "link", "github")
    assert code == 1 and len(lines) == 1
    detail = lines[0][lines[0].index("(") + 1:lines[0].index("). ")]
    assert detail.startswith("gh api user failed: Error: the token is missing. detail line 0 detail line 1")
    flat = " ".join(error.split())
    assert detail == "gh api user failed: " + flat[:300 - len("detail line 59") - 3].rstrip() + " … detail line 59"
    assert len(detail) <= len("gh api user failed: ") + 300 and "\n" not in detail and "  " not in detail


def test_a_gh_error_with_a_line_break_prints_one_line(wq, capsys):
    fake_tool(wq.bin, "gh", [("api user", {"exit": 1, "stderr": "HTTP 401: Bad credentials\n(https://api.github.com/user)\n"})])
    code, lines = run(capsys, "link", "github")
    assert code == 1 and lines == ["GitHub: needs sign-in (gh api user failed: HTTP 401: Bad credentials "
                                   "(https://api.github.com/user)). Run gh auth login, then bin/work-queue-setup.py link github"]


def test_any_source_error_with_a_line_break_prints_one_line(wq, capsys):
    fake_tool(wq.bin, "npx", [("mail,userPrincipalName", {"error": "Sign-in expired.\nRun workiq again."})])
    code, lines = run(capsys, "link", "outlook")
    assert code == 1 and lines == [f"Outlook: needs sign-in (Work IQ couldn't read /me: Sign-in expired. Run workiq again.). "
                                   f"{setup.SIGN_IN['outlook']}"]


def test_slack_reports_a_missing_uv_before_asking_for_a_token(wq, capsys):
    code, lines = run(capsys, "link", "slack")
    assert code == 1 and lines == [f"Slack: tool missing. {setup.INSTALL['uv']}"]


def test_link_github_and_outlook_probe_read_only(wq, capsys):
    fake_tool(wq.bin, "gh", [("api user", "octo\n")])
    fake_tool(wq.bin, "npx", [("mail,userPrincipalName", {"mail": None, "userPrincipalName": "me@corp.example"}),
                              ("$select=mail", {"mail": "me@corp.example"})])
    assert run(capsys, "link", "github", "--host", "ghe.example.com") == (0, ["GitHub: linked (ghe.example.com)"])
    assert (wq.bin / "gh.env").read_text() == "ghe.example.com\n"
    assert run(capsys, "link", "github") == (0, ["GitHub: linked (github.com)"])
    assert run(capsys, "link", "outlook") == (0, ["Outlook: linked (me@corp.example)"])
    assert wq.saved_sources() == {"github": {"skip_authors": []}, "outlook": {"address": "me@corp.example"}}
    assert calls(wq.bin, "npx")[0] == "-y @microsoft/workiq fetch -u /me?$select=mail,userPrincipalName"


def test_link_github_saves_the_repos_you_name_and_refuses_a_malformed_one(wq, capsys):
    fake_tool(wq.bin, "gh", [("api user", "octo\n")])
    linked = "GitHub: linked (github.com: octo-org/hello-world, octo-org/docs.js)"
    assert run(capsys, "link", "github", "--repo", "octo-org/hello-world", "--repo", "octo-org/docs.js") == (0, [linked])
    assert wq.saved_sources() == {"github": {"skip_authors": [], "repos": ["octo-org/hello-world", "octo-org/docs.js"]}}
    assert run(capsys, "status")[1][-1] == linked
    for bad in ("hello-world", "octo-org/hello/world", "https://github.com/octo-org/hello-world", "octo-org/", "octo org/x"):
        with pytest.raises(SystemExit) as ctx:
            setup.main(["link", "github", "--repo", bad])
        assert ctx.value.code == 2
        assert f"{bad!r} isn't a repository in OWNER/NAME form, like octo-org/hello-world" in capsys.readouterr().err
    assert wq.saved_sources()["github"]["repos"] == ["octo-org/hello-world", "octo-org/docs.js"]
    assert calls(wq.bin, "gh") == ["api user --jq .login"]


def test_link_slack_reads_the_workspace_from_your_token_and_signs_in_the_browser(wq, capsys, monkeypatch):
    fake_tool(wq.bin, "uv", [])
    code, lines = run(capsys, "link", "slack")
    assert code == 1 and lines[0].startswith("Slack: needs sign-in (Slack didn't accept your user token "
                                             "(SLACK_USER_TOKEN isn't set)). Set SLACK_USER_TOKEN in ~/.zprofile")
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-secret-value")
    answers = iter([{"ok": False, "error": "invalid_auth"},
                    {"ok": True, "url": "https://acme.slack.com/", "team_id": "T1", "enterprise_id": "E9"},
                    {"ok": True, "url": "https://acme.slack.com/", "team_id": "T1"}])
    monkeypatch.setattr(setup, "TRANSPORT", lambda method, params, token: next(answers))
    assert run(capsys, "link", "slack")[1][0].startswith("Slack: needs sign-in (Slack didn't accept your user token (invalid_auth))")
    fake_tool(wq.bin, "uv", [("signin", {"seq": [{"ok": False, "error": "Slack sign-in needed"}, {"ok": True, "items": []}]})])
    code, lines = run(capsys, "link", "slack")
    assert code == 1 and "no Slack session in the Work queue's browser window" in lines[0]
    assert run(capsys, "link", "slack") == (0, ["Slack: linked (https://acme.slack.com)"])
    assert wq.saved_sources()["slack"] == {"team_id": "T1", "workspace_url": "https://acme.slack.com", "close_after_days": 14}
    signin = calls(wq.bin, "uv")[-1]
    assert "https://app.slack.com/client/T1/later" in signin and "--wait 300" in signin and "--headless" not in signin
    assert "xoxp-secret-value" not in json.dumps(wq.saved_sources()) + capsys.readouterr().out + signin


def test_check_probes_each_linked_source_and_unlink_removes_it(wq, mail, capsys):
    fake_tool(wq.bin, "gh", [("api user", "octo\n")])
    fake_tool(wq.bin, "npx", [("", {"mail": "me@corp.example"})])
    fake_tool(wq.bin, "uv", [("list", {"ok": True, "items": []})])
    wq.sources({"slack": {"team_id": "T1", "workspace_url": "https://acme.slack.com"}, "gmail": {"accounts": [ACCT]},
                "calendar": {"accounts": [ACCT]}, "outlook": {"address": "me@corp.example"}, "github": {"host": "h"}})
    code, lines = run(capsys, "check")
    assert code == 1 and lines[0] == "Slack: linked (https://acme.slack.com)" and lines[1] == f"Gmail: linked ({ACCT})"
    assert lines[2] == (f"Calendar: {ACCT} has no secret iCal address in your Keychain. "
                        f"Run bin/work-queue-setup.py link calendar --account {ACCT}")
    assert lines[3:] == ["Outlook: linked (me@corp.example)", "GitHub: linked (h)"]
    assert mail.commands("LOGIN") == [f"LOGIN {ACCT}"] and not mail.commands("STORE")
    assert "--headless" in calls(wq.bin, "uv")[0]
    assert run(capsys, "unlink", "calendar") == (0, ["Calendar: unlinked"])
    assert run(capsys, "unlink", "calendar") == (0, ["Calendar: not linked"])
    assert run(capsys, "unlinked") == (0, ["calendar"])
    assert run(capsys, "check")[0] == 0
    assert "Calendar: not linked. Run bin/work-queue-setup.py link calendar" in run(capsys, "check")[1]


def test_bad_input_and_an_unreadable_settings_file(wq, capsys):
    with pytest.raises(SystemExit) as ctx:
        setup.main(["link"])
    assert ctx.value.code == 2 and "link needs a source" in capsys.readouterr().err
    wq.sources({})
    (wq.home / ".assistant/work-queue/sources.json").write_text("{torn")
    assert setup.main(["status"]) == 2
    assert "Can't read the Work queue settings" in capsys.readouterr().err


def test_the_refresh_command_and_the_script_entry_point(wq, capsys):
    fake_tool(wq.bin, "gh", [("search prs", [])])
    wq.sources({"github": {}})
    assert setup.main(["refresh"]) == 0
    assert "GitHub: ok — read 0 items" in capsys.readouterr().out
    proc = subprocess.run([sys.executable, str(REPO / "bin/work-queue-setup.py"), "unlinked"], capture_output=True,
                          text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert proc.returncode == 0 and proc.stdout.split() == ["slack", "gmail", "calendar", "outlook"]


def test_unlinking_slack_also_deletes_its_browser_profile_and_cookies(wq, capsys):
    wq.sources({"slack": {"team_id": "T1", "workspace_url": "https://acme.slack.com"}, "github": {}})
    cookies = wq.home / ".assistant/work-queue/browser-profile/Default/Cookies"
    cookies.parent.mkdir(parents=True)
    cookies.write_text("d=xoxd-session")
    assert run(capsys, "unlink", "github") == (0, ["GitHub: unlinked"])
    assert cookies.exists()
    assert run(capsys, "unlink", "slack") == (0, ["Slack: unlinked",
                                                  "Slack: removed the Work queue's browser profile and its Slack cookies"])
    assert not (wq.home / ".assistant/work-queue/browser-profile").exists()
    assert wq.saved_sources() == {}
    assert run(capsys, "unlink", "slack") == (0, ["Slack: not linked"])


def test_the_install_hint_uses_the_pinned_playwright(wq, capsys):
    from work_queue import tools

    assert tools.PLAYWRIGHT == "playwright==1.63.0"
    assert f"--with {tools.PLAYWRIGHT} python -m playwright install chromium" in setup.INSTALL["uv"]
    workflow = (REPO / ".github/workflows/quality.yml").read_text()
    assert tools.PLAYWRIGHT in workflow.split()
    assert tools.playwright_cmd("slack_browser.py", "list")[:6] == ["uv", "run", "--no-project", "--quiet", "--with",
                                                                      "playwright==1.63.0"]
