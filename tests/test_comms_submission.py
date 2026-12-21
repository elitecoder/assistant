"""Tests for the warm session's submission check and workspace liveness.

2026-09-27/28: warm sessions came up with the boot prompt typed but never
submitted, Slack messages sat in the prompt box for hours, and every refused
cmux connection was read as "workspace gone" and closed a healthy session.
These pin the pure pieces that now decide both: what's in the prompt box,
whether a transcript recorded a prompt, when to press Enter again, and whether
a cmux failure means the workspace is gone.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import comms_lib as cl
import comms_session as cs

RULE = "─" * 60


def _screen(box_lines: list[str], history: list[str] | None = None) -> str:
    return "\n".join([*(history or []), RULE, *box_lines, RULE,
                      "  main │ ●1 │ context 11% │ $2.13 │ #c2f4fe01",
                      "  ⏵⏵ bypass permissions on (shift+tab to cycle)"])


# ─── input_box_text ─────────────────────────────────────────────────────────


def test_input_box_text_reads_a_wrapped_prompt():
    """The live stuck boot prompt from 2026-09-28 wrapped across two rows."""
    screen = _screen(["❯ Read /x/prompt.md in full and execute every instruction in it. [boot",
                      "  20260928T153605Z-7988]"])
    box = cs.input_box_text(screen)
    assert box == "Read /x/prompt.md in full and execute every instruction in it. [boot 20260928T153605Z-7988]"


def test_input_box_text_empty_box_is_empty_string_not_none():
    assert cs.input_box_text(_screen(["❯ "])) == ""


def test_input_box_text_ignores_earlier_prompts_in_the_scrollback():
    """A past prompt starts with ❯ too, but only the fenced region is the box."""
    screen = _screen(["❯ "], history=["❯ Okay, how many active workspaces do you see?",
                                      "⏺ Twelve."])
    assert cs.input_box_text(screen) == ""


def test_input_box_text_none_without_a_box():
    assert cs.input_box_text("just some output\nno rules here") is None
    assert cs.input_box_text(f"{RULE}\nDo you trust this folder?\n{RULE}") is None
    assert cs.input_box_text(f"{RULE}\n{RULE}") is None


# ─── box_holds ──────────────────────────────────────────────────────────────


def test_box_holds_matches_a_marker_split_by_a_line_wrap():
    box = "[slack channel=C1 msg_ts=17905639 89.005039 send_cli=x] hi"
    assert cs.box_holds(box, "msg_ts=1790563989.005039")


def test_box_holds_collapsed_paste():
    assert cs.box_holds("[Pasted text #1 +12 lines]", "msg_ts=1")


def test_box_holds_false_for_other_text_or_empty():
    assert not cs.box_holds("something the user is typing", "msg_ts=1790563989.005039")
    assert not cs.box_holds("", "msg_ts=1")
    assert not cs.box_holds(None, "msg_ts=1")


# ─── transcript_has_submission / find_submission ─────────────────────────────


def _jsonl(path: Path, recs: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return path


MARK = "msg_ts=1790563989.005039"


def test_submission_counts_a_user_prompt(tmp_path):
    t = _jsonl(tmp_path / "t.jsonl", [
        {"type": "user", "entrypoint": "cli",
         "message": {"role": "user", "content": f"[slack channel=C1 {MARK}] Are you alive?"}}])
    assert cs.transcript_has_submission(t, MARK)


def test_submission_counts_text_blocks_and_queued_prompts(tmp_path):
    blocks = _jsonl(tmp_path / "a.jsonl", [
        {"type": "user", "message": {"role": "user",
                                     "content": [{"type": "text", "text": f"hi {MARK}"}]}}])
    queued = _jsonl(tmp_path / "b.jsonl", [
        {"type": "mode"},
        {"type": "user", "entrypoint": "cli", "message": {"role": "user", "content": "boot"}},
        {"type": "queue-operation", "operation": "enqueue", "content": f"hi {MARK}"}])
    assert cs.transcript_has_submission(blocks, MARK)
    assert cs.transcript_has_submission(queued, MARK)


def test_submission_ignores_a_headless_runs_queued_prompt(tmp_path):
    """2026-10-19: 8 of 159 proofgate `claude -p` transcripts held a Slack
    marker in a queue-operation record. Those records carry no entrypoint, and
    26 of them came before the first sdk-cli record."""
    queued = {"type": "queue-operation", "operation": "enqueue",
              "content": f"You are a verification gate. Trace: {MARK}"}
    before = _jsonl(tmp_path / "before.jsonl", [{"type": "atis-latch"}, queued])
    after = _jsonl(tmp_path / "after.jsonl", [
        {"type": "attachment", "entrypoint": "sdk-cli"}, queued])
    assert not cs.transcript_has_submission(before, MARK)
    assert not cs.transcript_has_submission(after, MARK)


def test_first_entrypoint_skips_records_that_only_nest_the_key(tmp_path):
    """Only a record's own top-level `entrypoint` counts."""
    t = _jsonl(tmp_path / "t.jsonl", [
        {"type": "attachment", "attachment": {"entrypoint": "cli"}},
        {"type": "attachment", "entrypoint": ["cli"]},
        {"type": "attachment", "entrypoint": "sdk-cli"},
        {"type": "queue-operation", "operation": "enqueue", "content": f"hi {MARK}"}])
    assert cs._first_entrypoint(t.read_bytes()) == "sdk-cli"
    assert not cs.transcript_has_submission(t, MARK)


def test_submission_ignores_tool_results_headless_runs_and_assistant_text(tmp_path):
    """The warm session greps logs that contain msg_ts markers, the proofgate
    Stop hook's headless run quotes its prompts, and the assistant may repeat
    one — none of those mean the prompt was submitted."""
    t = _jsonl(tmp_path / "t.jsonl", [
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": f"log line {MARK}"}]}},
        {"type": "user", "entrypoint": "sdk-cli",
         "message": {"role": "user", "content": f"verify this trace: {MARK}"}},
        {"type": "assistant", "message": {"role": "assistant",
                                          "content": [{"type": "text", "text": MARK}]}},
        {"type": "queue-operation", "operation": "dequeue"},
        {"type": "user", "message": "not-a-dict " + MARK},
    ])
    assert not cs.transcript_has_submission(t, MARK)


def test_submission_skips_corrupt_lines_and_missing_files(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(f"{{broken {MARK}\n\"a string {MARK}\"\n")
    assert not cs.transcript_has_submission(t, MARK)
    assert not cs.transcript_has_submission(tmp_path / "missing.jsonl", MARK)


def test_submission_found_behind_the_records_claude_writes_after_it(tmp_path):
    """2026-10-19: Claude Code 2.1.303 wrote ~516 KB of listings and request
    records within 0.7 s of the boot prompt, so a check that read only the
    last 256 KB never saw it and every warm spawn was abandoned."""
    t = _jsonl(tmp_path / "t.jsonl", [
        {"type": "mode"},
        {"type": "user", "entrypoint": "cli",
         "message": {"role": "user", "content": f"Read the prompt. {MARK}"}},
        *({"type": "attachment", "attachment": {"type": kind, "content": "x" * 200_000}}
          for kind in ("agent_listing_delta", "skill_listing", "instructions", "prompt_snapshot")),
    ])
    assert t.stat().st_size > 800_000
    assert cs.transcript_has_submission(t, MARK)


def test_submission_keeps_searching_past_a_non_prompt_match(tmp_path):
    t = _jsonl(tmp_path / "t.jsonl", [
        {"type": "assistant", "message": {"role": "assistant", "content": MARK}},
        {"type": "user", "message": {"role": "user", "content": f"hi {MARK}"}},
    ])
    assert cs.transcript_has_submission(t, MARK)


def test_submission_found_after_a_marker_line_that_is_not_utf8(tmp_path):
    t = tmp_path / "t.jsonl"
    good = json.dumps({"type": "user", "message": {"role": "user", "content": f"hi {MARK}"}})
    t.write_bytes(f'{{"type": "user", "x": "{MARK}'.encode() + b"\xff\xfe\"}\n" + good.encode() + b"\n")
    assert cs.transcript_has_submission(t, MARK)


def test_submission_false_for_an_empty_transcript(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text("")
    assert not cs.transcript_has_submission(t, MARK)


def test_submission_matches_a_last_line_without_a_newline(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": MARK}}))
    assert cs.transcript_has_submission(t, MARK)


def test_submission_droid_schema(tmp_path):
    t = _jsonl(tmp_path / "t.jsonl", [
        {"type": "message", "message": {"role": "user", "content": f"go {MARK}"}}])
    assert cs.transcript_has_submission(t, MARK)


def _prompt(text: str) -> dict:
    return {"type": "user", "entrypoint": "cli", "message": {"role": "user", "content": text}}


def test_find_submission_returns_the_transcript_that_recorded_it(tmp_path):
    """Binding follows the marker, not the newest file: the newest file here is
    a different session's."""
    hit = _jsonl(tmp_path / "hit.jsonl", [_prompt(f"x {MARK}")])
    other = _jsonl(tmp_path / "other.jsonl", [_prompt("unrelated")])
    os.utime(hit, (1000, 1000))
    os.utime(other, (2000, 2000))
    assert cs.find_submission(tmp_path, MARK, since=0) == str(hit)


def test_find_submission_skips_old_files_subagents_and_missing_dirs(tmp_path):
    old = _jsonl(tmp_path / "old.jsonl", [_prompt(f"x {MARK}")])
    os.utime(old, (1000, 1000))
    _jsonl(tmp_path / "sess" / "subagents" / "a.jsonl", [_prompt(f"x {MARK}")])
    assert cs.find_submission(tmp_path, MARK, since=5000) is None
    assert cs.find_submission(tmp_path / "nope", MARK, since=0) is None


def test_find_submission_skips_files_it_cannot_stat(tmp_path):
    (tmp_path / "dangling.jsonl").symlink_to(tmp_path / "gone.jsonl")
    hit = _jsonl(tmp_path / "hit.jsonl", [_prompt(f"x {MARK}")])
    assert cs.find_submission(tmp_path, MARK, since=0) == str(hit)


def test_find_submission_finds_nested_session_transcripts(tmp_path):
    nested = _jsonl(tmp_path / "sess" / "main.jsonl", [_prompt(f"x {MARK}")])
    assert cs.find_submission(tmp_path, MARK, since=0) == str(nested)


def test_boot_instruction_is_unique_per_nonce():
    a = cs.boot_instruction(Path("/p.md"), "n1")
    assert a.startswith("Read /p.md in full and execute every instruction in it.")
    assert "[boot n1]" in a
    assert a != cs.boot_instruction(Path("/p.md"), "n2")


def test_boot_instruction_names_your_assistant_repo_lessons_only_when_you_have_one(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    plain = "Read /p.md in full and execute every instruction in it. [boot n1]"
    assert cs.boot_instruction(Path("/p.md"), "n1") == plain
    lessons = tmp_path / ".assistant/saved-lessons"
    lessons.mkdir(parents=True)
    (lessons / "assistant.md").write_text("## Lessons\n\n<!-- lesson: other, scope: general, added: 2026-01-01 -->\nO.\n")
    (lessons / "assistant-repo.md").write_text("# Your assistant-repo lessons\n\n## Lessons\n\nBlurb.\n")
    assert cs.boot_instruction(Path("/p.md"), "n1") == plain
    (lessons / "assistant-repo.md").write_text(
        "# Your assistant-repo lessons\n\n## Lessons\n\n<!-- lesson: mine, scope: comms, added: 2026-01-01 -->\nM.\n")
    assert cs.boot_instruction(Path("/p.md"), "n1") == (
        f"Read /p.md in full and execute every instruction in it. Then read {lessons / 'assistant-repo.md'} "
        "and obey every rule in it. [boot n1]")


def test_boot_instruction_boots_with_the_plain_text_when_your_lessons_file_is_a_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".assistant/saved-lessons/assistant-repo.md").mkdir(parents=True)
    assert cs.boot_instruction(Path("/p.md"), "n1") == (
        "Read /p.md in full and execute every instruction in it. [boot n1]")


def test_boot_instruction_boots_with_the_plain_text_when_your_lessons_file_isnt_utf8(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    lessons = tmp_path / ".assistant/saved-lessons"
    lessons.mkdir(parents=True)
    (lessons / "assistant-repo.md").write_bytes(
        b"## Lessons\n\n<!-- lesson: mine, scope: comms, added: 2026-01-01 -->\nM \xff\xfe.\n")
    assert cs.boot_instruction(Path("/p.md"), "n1") == (
        "Read /p.md in full and execute every instruction in it. [boot n1]")


# ─── submit_until_confirmed ─────────────────────────────────────────────────


class FakeTerminal:
    """Records keystrokes; confirms after a given number of Enter presses."""

    def __init__(self, confirm_after_enters: int | None, box: str | None = None,
                 typed_box: str | None = "stuck msg_ts=1"):
        """`box` is what the prompt box shows before anything is typed;
        `typed_box` is what it shows once the daemon has typed its text."""
        self.confirm_after = confirm_after_enters
        self.box = box
        self.typed_box = typed_box
        self.typed = 0
        self.enters = 0
        self.now = 0.0

    def send_text(self):
        self.typed += 1
        self.box = self.typed_box

    def press_enter(self):
        self.enters += 1

    def read_box(self):
        return self.box

    def confirmed(self):
        return self.confirm_after is not None and self.enters >= self.confirm_after

    def sleep(self, sec):
        self.now += sec

    def clock(self):
        return self.now


def _submit(term: FakeTerminal, attempts=3, wait_sec=5):
    return cs.submit_until_confirmed(
        term.send_text, term.press_enter, term.read_box, term.confirmed, "msg_ts=1",
        attempts=attempts, wait_sec=wait_sec, sleep=term.sleep, clock=term.clock)


def test_submit_confirms_on_the_first_enter():
    term = FakeTerminal(confirm_after_enters=1)
    assert _submit(term)
    assert (term.typed, term.enters) == (1, 1)


def test_submit_presses_enter_again_when_the_box_still_holds_the_text():
    """The 2026-09-27 failure: Enter was lost and the text sat in the box."""
    term = FakeTerminal(confirm_after_enters=2)
    assert _submit(term)
    assert (term.typed, term.enters) == (1, 2), "text typed once, Enter pressed twice"


def test_submit_gives_up_after_the_attempt_budget():
    term = FakeTerminal(confirm_after_enters=None)
    assert not _submit(term, attempts=3)
    assert (term.typed, term.enters) == (1, 3)


def test_submit_never_presses_enter_on_a_box_without_the_marker():
    """If the box holds someone else's text (or nothing), a retry could submit
    the wrong thing — so no extra Enter, and no retyping."""
    for box in ("the user is typing here", "", None):
        term = FakeTerminal(confirm_after_enters=None, typed_box=box)
        assert not _submit(term)
        assert (term.typed, term.enters) == (1, 1)


def test_submit_waits_the_full_window_before_retrying():
    term = FakeTerminal(confirm_after_enters=None)
    _submit(term, attempts=2, wait_sec=5)
    assert term.now >= 10


# ─── liveness ───────────────────────────────────────────────────────────────


def test_classify_tree_result():
    assert cs.classify_tree_result(0, "") == cs.ALIVE
    assert cs.classify_tree_result(1, "Error: invalid_params: Missing or invalid workspace_id") == cs.GONE
    # The 2026-09-27 stall signature: exit 1, but cmux never answered.
    refused = ("Error: Failed to connect to socket at /x/cmux.sock "
               "(Connection refused, errno 61)")
    assert cs.classify_tree_result(1, refused) == cs.UNKNOWN
    assert cs.classify_tree_result(-1, "timeout after 10s") == cs.UNKNOWN
    assert cs.classify_tree_result(1, None) == cs.UNKNOWN


def test_ref_listed_matches_whole_refs_only():
    listing = "  workspace:258  assistant-comms (warm) #ea290b [258]\n  workspace:1  Build [1]"
    assert cs.ref_listed(listing, "workspace:258")
    assert cs.ref_listed(listing, "workspace:1")
    assert not cs.ref_listed(listing, "workspace:25")
    assert not cs.ref_listed(listing, "workspace:2")


def test_resolve_workspace_state_retries_through_a_blip():
    answers = iter([cs.UNKNOWN, cs.ALIVE])
    slept: list = []
    assert cs.resolve_workspace_state(lambda: next(answers), attempts=3, retry_sec=2,
                                      sleep=slept.append) == cs.ALIVE
    assert slept == [2]


def test_resolve_workspace_state_returns_gone_at_once_and_unknown_when_silent():
    slept: list = []
    assert cs.resolve_workspace_state(lambda: cs.GONE, sleep=slept.append) == cs.GONE
    assert slept == []
    assert cs.resolve_workspace_state(lambda: cs.UNKNOWN, attempts=3, retry_sec=1,
                                      sleep=slept.append) == cs.UNKNOWN
    assert slept == [1, 1], "no sleep after the last try"


def test_submit_only_presses_enter_when_an_earlier_try_left_the_text_in_the_box():
    """Retyping would put two copies in the box and send the message twice in
    one turn."""
    term = FakeTerminal(confirm_after_enters=1, box="[slack channel=C msg_ts=1] hi")
    assert _submit(term)
    assert (term.typed, term.enters) == (0, 1)


def test_submit_types_its_text_even_when_an_old_paste_sits_in_the_box():
    """A stale "[Pasted text" says nothing about this prompt, so the text is
    still typed; the paste only matters for Enter retries."""
    term = FakeTerminal(confirm_after_enters=1, box="[Pasted text #1 +40 lines]")
    assert _submit(term)
    assert (term.typed, term.enters) == (1, 1)


def test_submit_does_not_retype_a_prompt_that_already_landed():
    """A retry after an earlier try's prompt was recorded late must not send
    it again."""
    term = FakeTerminal(confirm_after_enters=0)
    assert _submit(term)
    assert (term.typed, term.enters) == (0, 0)


# ─── probe_workspace ────────────────────────────────────────────────────────


class FakeCmux:
    def __init__(self, tree, listing):
        self.tree, self.listing, self.calls = tree, listing, []

    def __call__(self, argv, timeout=30):
        self.calls.append(argv[1])
        if argv[1] == "list-windows":
            return self.listing[0], ONE_WINDOW, self.listing[2]
        return self.tree if argv[1] == "tree" else self.listing


PATHS = cl.Paths.from_env({"HOME": "/h", "COMMS_HOME": "/h"})
ONE_WINDOW = '[{"id": "W1", "index": 0, "key": true}]'
LISTING = (0, "  workspace:258  assistant-comms (warm) #ea290b [258]\n", "")
REFUSED = (1, "", "Error: Failed to connect to socket (Connection refused, errno 61)")


def test_probe_workspace_trusts_a_definite_tree_answer():
    alive = FakeCmux((0, "{}", ""), LISTING)
    assert cs.probe_workspace(PATHS, "workspace:258", run=alive) == cs.ALIVE
    gone = FakeCmux((1, "", "Error: invalid_params: Missing or invalid workspace_id"), LISTING)
    assert cs.probe_workspace(PATHS, "workspace:258", run=gone) == cs.GONE
    assert alive.calls == ["tree"] and gone.calls == ["tree"]


def test_probe_workspace_settles_an_unclear_tree_with_the_workspace_list():
    assert cs.probe_workspace(PATHS, "workspace:258", run=FakeCmux(REFUSED, LISTING)) == cs.ALIVE
    assert cs.probe_workspace(PATHS, "workspace:25", run=FakeCmux(REFUSED, LISTING)) == cs.GONE
    assert cs.probe_workspace(PATHS, "workspace:258",
                              run=FakeCmux(REFUSED, REFUSED)) == cs.UNKNOWN


# ─── deliver_boot ───────────────────────────────────────────────────────────


def test_deliver_boot_binds_the_transcript_holding_this_boots_nonce(tmp_path, monkeypatch):
    """An older transcript with an earlier boot prompt must not be picked, even
    though it's newer on disk than nothing and carries the same instruction."""
    monkeypatch.setattr(cs, "project_dir_for_cwd", lambda cwd, agent="claude": tmp_path)
    old = _jsonl(tmp_path / "old.jsonl", [_prompt(cs.boot_instruction(Path("/p.md"), "earlier"))])
    typed: list[str] = []

    def fake_submit(paths, surface_ref, text, marker, confirmed, agent=None):
        typed.append(text)
        assert agent == "claude", "the prompt box is read as the session's agent"
        assert not confirmed(), "nothing has recorded this boot yet"
        _jsonl(tmp_path / "new.jsonl", [_prompt(text)])
        return confirmed()

    got = cs.deliver_boot(PATHS, "surface:1", "/cwd", Path("/p.md"), "claude", submit_fn=fake_submit)
    assert got == str(tmp_path / "new.jsonl") and got != str(old)
    assert typed[0].startswith("Read /p.md in full") and "[boot " in typed[0]


def test_deliver_boot_none_when_never_submitted(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "project_dir_for_cwd", lambda cwd, agent="claude": tmp_path)
    got = cs.deliver_boot(PATHS, "surface:1", "/cwd", Path("/p.md"), "claude",
                          submit_fn=lambda *a, **k: False)
    assert got is None


# ─── live wrappers, driven through stubs ────────────────────────────────────


def _record_rpc(monkeypatch):
    calls: list = []
    monkeypatch.setattr(cs, "_cmux_rpc",
                        lambda p, method, params, timeout=15: calls.append((method, params)))
    return calls


def _recorded(surface_ref):
    """Typing is only allowed inside a scope that has written its intent (these two tests used to type bare)."""
    return cs.typing_scope(PATHS, "workspace:4", surface_ref, "slack-message", kind="tap",
                           ref="slack:1793613610.000100", slack_ts="1793613610.000100")


def test_send_enter_writes_a_carriage_return(monkeypatch):
    """send_key enter left prompts unsent on never-shown workspaces; a "\\r"
    through send_text submits them."""
    calls = _record_rpc(monkeypatch)
    with _recorded("surface:9"):
        cs.send_enter(PATHS, "surface:9")
    assert calls == [("surface.send_text", {"surface_id": "surface:9", "text": "\r"})]


def test_submit_types_once_then_presses_enter(monkeypatch):
    calls = _record_rpc(monkeypatch)
    monkeypatch.setattr(cs, "_surface_read_text", lambda p, s, lines=200: _screen(["❯ "]))
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)
    seen = iter([False, True])
    with _recorded("surface:9"):
        assert cs.submit(PATHS, "surface:9", "hello msg_ts=5\n", "msg_ts=5", lambda: next(seen))
    assert calls == [("surface.send_text", {"surface_id": "surface:9", "text": "hello msg_ts=5"}),
                     ("surface.send_text", {"surface_id": "surface:9", "text": "\r"})]


def test_workspace_state_retries_the_probe(monkeypatch):
    answers = iter([cs.UNKNOWN, cs.GONE])
    monkeypatch.setattr(cs, "probe_workspace", lambda p, ref: next(answers))
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)
    assert cs.workspace_state(PATHS, "workspace:1") == cs.GONE


def test_close_own_workspace_matches_whole_refs_only(monkeypatch):
    """workspace:25 is a user's workspace; the listing only has the warm
    workspace:258. The old substring check would have closed workspace:25."""
    closed: list = []

    def fake_run(argv, timeout=30):
        if argv[1] == "list-windows":
            return 0, ONE_WINDOW, ""
        if argv[1] == "list-workspaces":
            return 0, "  workspace:258  assistant-comms (warm) #ea290b [258]\n  workspace:25  Build [25]\n", ""
        closed.append(argv[-1])
        return 0, "", ""

    monkeypatch.setattr(cl, "run_cmd", fake_run)
    logs: list = []
    cs.close_own_workspace(PATHS, "workspace:25", log=logs.append)
    assert closed == [] and "skip close workspace:25" in logs[0]
    cs.close_own_workspace(PATHS, "workspace:258", log=logs.append)
    assert closed == ["workspace:258"]


def _close_with(monkeypatch, close_results):
    """Run close_own_workspace on a listed warm workspace whose close attempts
    return `close_results` in turn; returns (close argvs, log lines)."""
    calls: list = []
    results = iter(close_results)

    def fake_run(argv, timeout=30):
        if argv[1] == "list-windows":
            return 0, ONE_WINDOW, ""
        if argv[1] == "list-workspaces":
            return 0, "  workspace:1000010024  assistant-comms (warm) #ea290b [2]\n", ""
        calls.append(argv[1:])
        return next(results)

    monkeypatch.setattr(cl, "run_cmd", fake_run)
    logs: list = []
    cs.close_own_workspace(PATHS, "workspace:1000010024", log=logs.append)
    return calls, logs


def test_close_own_workspace_forces_when_cmux_asks_to_confirm(monkeypatch):
    """cmux 0.65 refuses to close a workspace with a running process unless
    forced, which left every failed warm spawn open (2026-10-19)."""
    refused = (1, "", "Error: confirmation_required: Workspace has a running process; "
                      "retry with --force")
    calls, logs = _close_with(monkeypatch, [refused, (0, "OK workspace:1000010024", "")])
    assert calls == [["close-workspace", "--workspace", "workspace:1000010024"],
                     ["close-workspace", "--workspace", "workspace:1000010024", "--force"]]
    assert logs == ["closed prior warm workspace workspace:1000010024"]


def test_close_own_workspace_never_forces_past_other_errors(monkeypatch):
    calls, logs = _close_with(monkeypatch, [(1, "", "Error: not_found")])
    assert calls == [["close-workspace", "--workspace", "workspace:1000010024"]]
    assert logs == ["close workspace:1000010024 rc=1: Error: not_found"]


# ─── a busy Copilot records a typed prompt only when its turn ends ──────────


def _busy_submit(term, busy, confirm_at, busy_wait_sec=600):
    return cs.submit_until_confirmed(
        term.send_text, term.press_enter, term.read_box,
        lambda: term.now >= confirm_at, "msg_ts=1",
        attempts=3, wait_sec=5, sleep=term.sleep, clock=term.clock,
        busy=busy, busy_wait_sec=busy_wait_sec)


def test_a_busy_session_that_took_the_text_is_waited_on_until_its_turn_ends():
    term = FakeTerminal(confirm_after_enters=None, typed_box="")
    assert _busy_submit(term, busy=lambda: True, confirm_at=200)
    assert (term.typed, term.enters) == (1, 1), "no retyping, no extra Enter"


def test_the_busy_wait_has_a_limit():
    term = FakeTerminal(confirm_after_enters=None, typed_box="")
    assert not _busy_submit(term, busy=lambda: True, confirm_at=10_000, busy_wait_sec=60)
    assert term.now < 200


def test_no_busy_wait_when_the_text_is_still_in_the_box_or_the_session_is_idle():
    held = FakeTerminal(confirm_after_enters=None)
    assert not _busy_submit(held, busy=lambda: True, confirm_at=100)
    idle = FakeTerminal(confirm_after_enters=None, typed_box="")
    assert not _busy_submit(idle, busy=lambda: False, confirm_at=100)
    assert held.now < 100 and idle.now < 100


def test_copilot_submit_waits_while_its_screen_shows_a_turn_running(monkeypatch):
    screen = {"text": "╻\n┃\n╹\n ● Working (12s) · ctrl+c interrupt"}
    seen = {}
    monkeypatch.setattr(cs, "_surface_read_text", lambda paths, ref, lines=200: screen["text"])
    monkeypatch.setattr(cs, "submit_until_confirmed", lambda *a, **k: seen.update(k) or True)
    cs.submit(object(), "surface:1", "hi msg_ts=1", "msg_ts=1", lambda: False, agent="copilot")
    assert seen["busy"]()
    screen["text"] = "╻\n┃\n╹\n ← open sidebar · Interactive · Allow All · / commands · ? help"
    assert not seen["busy"]()
    screen["text"] = "╻\n┃\n╹\n ● Working (12s) · ctrl+c interrupt"
    for agent in ("claude", "droid"):
        cs.submit(object(), "surface:1", "hi msg_ts=1", "msg_ts=1", lambda: False, agent=agent)
        assert not seen["busy"](), f"{agent} never waits on a busy screen"
