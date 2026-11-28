"""src/assistant/why.py: the steps one piece of work went through, in plain sentences, from the records on this Mac."""
from __future__ import annotations

import json
import re
import sqlite3
import sys
import time

import pytest

from assistant import effects, feedback, telemetry, why
from work_queue import traces

TRACE = "tr-" + "ab" * 8
NOW = 1_795_000_000.0


def ev(kind, ts, subject="", **fields):
    return {"id": "x", "ts": ts, "kind": kind, "trace": TRACE, "subject": subject, "component": "", "fields": fields}


def one(record, **kw):
    steps = why.steps_of([record], **kw)
    assert len(steps) == 1, (record, steps)
    return steps[0]["text"]


def effect(cls, outcome="done", **kw):
    return {"id": "ef-" + "0" * 16, "class": cls, "authorized_by": {"kind": "tap"}, "t": NOW, "finished_t": NOW + 1,
            "outcome": outcome, "verified": True, "error": "", "undoes": "", **kw}


def text_of(e, now=NOW + 5):
    return why.steps_of([], [e], now=now)[0]["text"]


# --- the sentences ----------------------------------------------------------------------------------------------

def test_a_first_sighting_is_the_oldest_step_says_where_when_a_record_does_and_comes_only_when_the_time_is_known():
    steps = why.steps_of([ev("task", NOW, "td-1", state="done", prev_state="open")], first=NOW - 100, now=NOW + 1)
    assert [(s["kind"], s["text"]) for s in steps] == [("first_seen", "Assistant first saw this."),
                                                      ("task", "The agent reported it finished.")]
    assert why.steps_of([], first=None) == []
    for source, name in (("github", "GitHub"), ("slack", "Slack"), ("gmail", "Gmail"), ("outlook", "Outlook")):
        assert why.steps_of([], first=NOW, now=NOW + 1, source=name)[0]["text"] == f"Assistant first saw this, in {name}."


@pytest.mark.parametrize("fields, said", [
    ({"verdict": "you", "lane": "do_first"}, "The model sorted it into Do first and suggested you do it yourself."),
    ({"verdict": "agent", "lane": "promise"}, "The model sorted it into Promise and said an agent can finish it."),
    ({"verdict": "handoff", "lane": "week"}, "The model sorted it into This week and suggested you hand it off."),
    ({"verdict": "drop", "lane": "optional"}, "The model sorted it into Optional and suggested you drop it."),
    ({"verdict": "you"}, "The model looked at it and suggested you do it yourself."),
    ({"verdict": "mystery", "lane": "nowhere"}, "The model looked at it."),
])
def test_a_sorted_row_says_the_lane_and_the_suggestion_with_the_page_s_own_words(fields, said):
    assert one(ev("triage_verdict", NOW, **fields)) == said


def test_a_sorted_row_names_the_model_and_the_sorting_rules_only_when_telemetry_takes_them_as_names():
    base = {"verdict": "you", "lane": "do_first"}
    text = one(ev("triage_verdict", NOW, model="claude-sonnet-4", prompt_version="rubric-1a2b3c4d", **base))
    assert text.endswith(" Model: claude-sonnet-4. Sorting rules: version 1a2b3c4d.")
    assert one(ev("triage_verdict", NOW, model="claude-sonnet-4", **base)).endswith(" Model: claude-sonnet-4.")
    assert one(ev("triage_verdict", NOW, prompt_version="other-rules", **base)).endswith(" Sorting rules: other-rules.")
    for odd in ("two words <b>", 7, "person@example.com", "-".join(["xoxb", "1234", "5678", "abcdefghijk"]),
                "https://evil.example/x", "Users/someone/secret.txt"):
        said = one(ev("triage_verdict", NOW, model=odd, prompt_version=odd, **base))
        assert "Model" not in said and "rules" not in said, odd


def test_when_telemetry_cannot_check_a_name_no_name_is_shown(monkeypatch):
    from assistant import records
    monkeypatch.setattr(records, "name_of", lambda value: 1 / 0)
    said = one(ev("triage_verdict", NOW, verdict="you", lane="do_first", model="claude-sonnet-4", prompt_version="rubric-1a2b3c4d"))
    assert said == "The model sorted it into Do first and suggested you do it yourself."
    assert why.steps_of([ev("check", NOW, "td-1", name="new-check")]) == []


@pytest.mark.parametrize("reason, said", [
    ("call_failed", "the model's answer didn't come back"), ("bad_answer", "the model's answer couldn't be used"),
    ("not_answered", "the model left this one out of its answer"), ("out_of_time", "the sorting run ran out of time"),
    ("spend_limit", "today's spend limit for sorting was reached"), ("no_model", "no model is set up for sorting"),
])
def test_an_unsorted_row_says_why_in_one_clause_for_each_reason(reason, said):
    step = why.steps_of([ev("triage_verdict", NOW, verdict="unsorted", reason=reason)])[0]
    assert (step["kind"], step["text"]) == ("unsorted", f"The model didn't sort it: {said}.")


def test_an_unsorted_row_with_a_reason_nobody_knows_yet_is_still_said():
    assert one(ev("triage_verdict", NOW, verdict="unsorted", reason="a_new_one")) == "The model didn't sort it."


def test_a_task_made_from_the_row_says_how_it_was_sent_and_which_task_it_became():
    assert one(ev("task", NOW, "td-12", state="open", origin="work-queue", mode="assist")) == \
        "You sent it to an agent for a first pass. It became task td-12."
    assert one(ev("task", NOW, "td-12", state="open", origin="work-queue", mode="handsoff")) == \
        "You sent it to an agent, hands-off. It became task td-12."
    assert one(ev("task", NOW, "", state="open", origin="work-queue")) == "You sent it to an agent for a first pass."
    assert one(ev("task", NOW, "not-an-id", state="open", origin="work-queue")) == "You sent it to an agent for a first pass."


@pytest.mark.parametrize("origin, with_id, without", [
    ("manual", "Task td-12 was made for it.", "A task was made for it."),
    ("goal", "Assistant's goal planner made task td-12 for it.", "Assistant's goal planner made a task for it."),
    ("agent", "An agent made task td-12 for it.", "An agent made a task for it."),
    ("slack", "Task td-12 was made for it.", "A task was made for it."),
])
def test_a_task_made_by_someone_else_says_who_without_claiming_it_was_assistant_when_it_may_have_been_you(origin, with_id, without):
    assert one(ev("task", NOW, "td-12", state="open", origin=origin)) == with_id
    assert one(ev("task", NOW, "x" * 5, state="open", origin=origin)) == without
    assert one(ev("task", NOW, "td-12\n<b>", state="open", origin=origin)) == without, "an id that isn't one is not shown"


@pytest.mark.parametrize("state, said", [
    ("done", "The agent reported it finished."), ("blocked", "The agent reported it is blocked."),
    ("removed", "The task was removed."), ("deferred", "The task was put off."),
])
def test_a_task_changing_state_says_so(state, said):
    assert one(ev("task", NOW, "td-1", state=state, prev_state="in-progress")) == said


def test_a_task_coming_back_to_open_is_queued_again_and_one_marked_as_started_says_so_unless_a_start_just_said_it():
    assert one(ev("task", NOW, "td-1", state="open", prev_state="blocked")) == "The task was queued to start again."
    assert one(ev("task", NOW, "td-1", state="in-progress", prev_state="blocked")) == "The task was marked as started."
    start = ev("dispatch", NOW, "td-1", outcome="done", ok=True)
    after = ev("task", NOW + 0.01, "td-1", state="in-progress", prev_state="open")
    assert [s["text"] for s in why.steps_of([start, after])] == ["Assistant started an agent on it."]
    late = ev("task", NOW + why.JUST_AFTER + 1, "td-1", state="in-progress", prev_state="open")
    assert [s["text"] for s in why.steps_of([start, late])] == ["Assistant started an agent on it.", "The task was marked as started."]
    before = ev("task", NOW - 1, "td-1", state="in-progress", prev_state="open")
    assert len(why.steps_of([before, start])) == 2, "only a start that came first explains it"


def test_a_task_in_a_state_nobody_knows_is_left_out():
    assert why.steps_of([ev("task", NOW, "td-1", state="vanished", prev_state="open")]) == []


def test_a_start_says_whether_the_agent_got_the_instruction_and_leaves_the_workspace_id_out():
    assert one(ev("dispatch", NOW, "td-1", outcome="done", workspace="workspace:1000010013", confirmed=True)) == \
        "Assistant started an agent on it."
    assert one(ev("dispatch", NOW, "td-1", outcome="done", workspace="workspace:1000010013", confirmed=False)) == \
        "Assistant started an agent on it. It couldn't confirm the session got the instruction. Look at the session to check."


@pytest.mark.parametrize("reason, said", [
    ("session_tool_down", "Assistant tried to start an agent and couldn't: cmux didn't answer. It will try again by itself."),
    ("no_workspace", "Assistant tried to start an agent and couldn't: cmux couldn't open a workspace for it. It will try again by itself."),
    ("no_surface", "Assistant tried to start an agent and couldn't: the new workspace had no window to type in. It will try again by itself."),
    ("todo_not_marked", "Assistant started an agent on it, but couldn't mark the task as started, so it may start a second one by itself."),
    ("other", "Assistant tried to start an agent and couldn't: something went wrong."),
    ("a_value_nobody_knows", "Assistant tried to start an agent and couldn't."),
    (None, "Assistant tried to start an agent and couldn't."),
])
def test_a_failed_start_says_only_what_is_true_for_each_reason_and_promises_a_retry_only_where_there_is_one(reason, said):
    step = why.steps_of([ev("dispatch", NOW, "td-1", outcome="failed", reason=reason)])[0]
    assert (step["kind"], step["text"]) == ("start_failed", said)
    assert ("try again" in said) == (reason in ("session_tool_down", "no_workspace", "no_surface"))


def test_a_start_that_stopped_because_the_session_was_not_ready_says_whether_the_task_was_parked():
    parked = one(ev("dispatch", NOW, "td-1", outcome="failed", reason="session_not_ready", workspace="workspace:1000010013"))
    assert parked == ("Assistant tried to start an agent and couldn't: the agent session wasn't ready for it. The task is "
                      "marked as started and Assistant won't start it again by itself. To run it again, remove task td-1 "
                      "on the Tasks tab of the Assistant dashboard and send the row to an agent again.")
    nameless = one(ev("dispatch", NOW, "", outcome="failed", reason="session_not_ready", workspace="workspace:1000010013"))
    assert "remove the task on the Tasks tab" in nameless and "td-" not in nameless
    retry = one(ev("dispatch", NOW, "td-1", outcome="failed", reason="session_not_ready"))
    assert retry == ("Assistant tried to start an agent and couldn't: the agent session wasn't ready for it. "
                     "It will try again by itself.")


def test_every_reason_telemetry_knows_for_a_failed_start_has_its_own_sentence():
    assert set(telemetry.DISPATCH_REASON) - {"session_not_ready", "typing_refused", "session_refused_text"} <= set(why.START_FAILED)
    assert {"typing_refused", "session_refused_text"} <= set(telemetry.DISPATCH_REASON) and set(why.REFUSED) == {"typing_refused", "session_refused_text"}


def test_another_outcome_of_a_start_is_left_out():
    assert why.steps_of([ev("dispatch", NOW, "td-1", outcome="skipped")]) == []


def test_a_check_names_what_it_found_and_an_unknown_check_is_shown_by_its_name_when_telemetry_takes_it_as_one():
    assert one(ev("check", NOW, "td-1", name="pr-merged")) == "Assistant checked the result: the pull request is merged."
    assert one(ev("check", NOW, "td-1", name="pr-closed")).endswith("the pull request is merged or closed.")
    assert "you commented on or reviewed" in one(ev("check", NOW, "td-1", name="you-commented"))
    assert "you replied in its Slack thread" in one(ev("check", NOW, "td-1", name="you-replied"))
    assert "looks cleared" in one(ev("check", NOW, "td-1", name="unblocked"))
    assert one(ev("check", NOW, "td-1", name="new-check")) == "Assistant ran a check on the result (new-check)."
    assert why.steps_of([ev("check", NOW, "td-1", name="two words")]) == []
    assert why.steps_of([ev("check", NOW, "td-1", name="person@example.com")]) == []


def test_a_kind_nobody_knows_is_left_out_and_the_copies_of_the_other_records_are_not_shown_twice():
    assert why.steps_of([ev("source_fetch", NOW), ev("model_call", NOW), ev("effect", NOW), ev("feedback", NOW),
                         {"kind": "task", "ts": NOW, "subject": "", "fields": None}, "not a record",
                         {"kind": "task", "ts": "soon", "subject": "", "fields": {"state": "done"}}]) == []


# --- the ledger -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cls, said", [
    ("gmail.archive", "Archived in Gmail"), ("gmail.unarchive", "Moved back to your Gmail inbox"),
    ("gmail.mark_read", "Marked read in Gmail"), ("gmail.trash", "Moved to Gmail Trash"),
    ("gmail.untrash", "Taken out of Gmail Trash"), ("mail.unsubscribe", "Sent the unsubscribe request"),
    ("slack.save.complete", "Marked done in Slack"), ("slack.save.uncomplete", "Reopened in Slack"),
])
def test_a_finished_change_says_what_was_done_for_each_class_in_the_ledger(cls, said):
    assert text_of(effect(cls)) == f"{said}, because you pressed the button."


def test_every_class_the_ledger_knows_has_a_phrase_and_every_kind_of_approval_has_one():
    assert set(why.EFFECTS) == set(effects.CLASSES)
    assert set(why.BECAUSE) == set(effects.KINDS)


@pytest.mark.parametrize("kind, said", [
    ("tap", "because you pressed the button."), ("decision", "because you approved it."),
    ("owner_flag", "because of a setting you turned on."), ("standing", "because of a standing rule you set.")])
def test_a_change_says_what_allowed_it(kind, said):
    assert text_of(effect("gmail.archive", authorized_by={"kind": kind})) == f"Archived in Gmail, {said}"


def test_a_change_with_an_authorization_nobody_knows_says_nothing_about_it_and_an_unconfirmed_one_says_so():
    assert text_of(effect("gmail.archive", authorized_by={"kind": "new"})) == "Archived in Gmail."
    assert text_of(effect("gmail.archive", authorized_by=None)) == "Archived in Gmail."
    assert text_of(effect("gmail.archive", verified=False)) == \
        "Archived in Gmail, because you pressed the button. It couldn't be confirmed."


@pytest.mark.parametrize("error, said", [("timeout", " (time-out)"), ("network", " (network problem)"),
                                         ("tool failed", " (the tool failed)"), ("http 503", " (error 503)"),
                                         ("other", ""), ("", ""), ("some words that are not on the list", "")])
def test_a_failed_change_says_how_and_never_repeats_an_error_text_it_doesnt_know(error, said):
    assert text_of(effect("gmail.archive", "failed", error=error)) == f"Tried to archive it in Gmail and it failed{said}."


def test_a_change_with_no_answer_may_or_may_not_have_happened_and_one_still_going_is_in_progress():
    assert text_of(effect("mail.unsubscribe", "unknown")) == \
        "Tried to send the unsubscribe request but didn't hear back, so it may or may not have gone through."
    open_now = effect("gmail.archive", None, finished_t=None)
    assert text_of(open_now, now=NOW + 5) == "Archiving it in Gmail is in progress."
    assert text_of(open_now, now=NOW + why.IN_FLIGHT_SEC) == \
        "Tried to archive it in Gmail but didn't hear back, so it may or may not have gone through."
    assert why.steps_of([], [open_now], now=NOW + 5)[0]["at"] == NOW


def test_a_change_begun_in_the_future_after_the_clock_went_back_is_not_known_to_be_in_progress():
    ahead = effect("gmail.archive", None, finished_t=None, t=NOW + 3 * why.IN_FLIGHT_SEC)
    assert text_of(ahead, now=NOW) == \
        "Tried to archive it in Gmail but didn't hear back, so it may or may not have gone through."
    near = effect("gmail.archive", None, finished_t=None, t=NOW + 5)
    assert text_of(near, now=NOW) == "Archiving it in Gmail is in progress."


def test_a_change_that_undoes_another_says_which_and_a_class_nobody_knows_gets_a_general_sentence():
    undo = effect("gmail.unarchive", id="ef-" + "1" * 16, undoes="ef-" + "0" * 16)
    steps = why.steps_of([], [effect("gmail.archive"), undo], now=NOW + 5)
    assert steps[1]["text"] == ("Moved back to your Gmail inbox, because you pressed the button. "
                                "This undid the earlier archive.")
    assert text_of(effect("gmail.something_new")) == "Assistant made a change outside itself because of it."


def test_a_step_with_a_time_that_cant_be_one_is_left_out():
    odd = [effect("gmail.archive", t=1e14, finished_t=1e14), effect("gmail.mark_read", t=float("inf"), finished_t=None),
           effect("gmail.trash", t=NOW, finished_t=NOW + 1)]
    assert [s["text"][:6] for s in why.steps_of([], odd, now=NOW + 5)] == ["Moved "]
    tomorrow = effect("gmail.archive", t=NOW + why.FUTURE_SEC + 10, finished_t=NOW + why.FUTURE_SEC + 10)
    assert why.steps_of([], [tomorrow], now=NOW) == []
    just = effect("gmail.archive", t=NOW + why.FUTURE_SEC - 10, finished_t=NOW + why.FUTURE_SEC - 10)
    assert len(why.steps_of([], [just], now=NOW)) == 1
    assert why.steps_of([ev("task", 0, "td-1", state="done", prev_state="open")]) == []


# --- what you said ----------------------------------------------------------------------------------------------

def say(signal, **kw):
    return {"id": "fb-" + "0" * 16, "ts": "2026-11-20T10:00:00Z", "signal": signal, "kind": "row", **kw}


@pytest.mark.parametrize("signal, said", [
    ("done", "You marked it done."), ("drop", "You dropped it."), ("snooze", "You snoozed it."),
    ("undo", "You undid your last change on it."), ("send", "You sent it to an agent for a first pass."),
    ("send_handsoff", "You sent it to an agent, hands-off."), ("approve", "You approved it."),
    ("keep", "You chose to keep it."), ("archive", "You archived it."), ("mark_read", "You marked it read."),
    ("used_draft", "You used the draft."), ("kept_result", "You marked the result done."),
    ("tell", "You told Assistant something about it."), ("retract", "You took something back."),
    ("thumbs_down", "You said this is wrong."),
])
def test_what_you_said_has_a_phrase_for_each_signal_the_record_knows(signal, said):
    steps = why.steps_of([], [], [say(signal)], now=1_800_000_000)
    assert (steps[0]["kind"], steps[0]["text"]) == ("feedback", said)


def test_every_signal_and_reason_the_feedback_record_knows_has_a_phrase():
    assert set(why.FEEDBACK) | {"thumbs_down", "retract"} == set(feedback.SIGNALS)
    assert set(why.SAID) == set(feedback.REASONS) | {"bad_draft"}
    assert set(why.TOOK_BACK) == set(feedback.TAKE_BACK)


@pytest.mark.parametrize("taken, said", [
    ("thumbs_down", "You took back your “this is wrong”."), ("tell", "You took back what you told Assistant."),
    ("used_draft", "You took back “used the draft”."), ("done", "You took something back.")])
def test_a_take_back_says_what_was_taken_back(taken, said):
    target = {**say(taken), "id": "fb-" + "1" * 16}
    steps = why.steps_of([], [], [target, say("retract", amends="fb-" + "1" * 16, ts="2026-11-20T10:05:00Z")], now=1_800_000_000)
    assert steps[-1]["text"] == said


def test_a_reason_a_draft_and_a_result_are_named_for_what_they_are_about():
    assert why.steps_of([], [], [say("thumbs_down", reason="not_important", amends="fb-1")], now=1_800_000_000)[0]["text"] == \
        "You said why: not important."
    assert why.steps_of([], [], [say("thumbs_down", kind="draft")], now=1_800_000_000)[0]["text"] == "You said this draft is wrong."
    assert why.steps_of([], [], [say("thumbs_down", kind="result")], now=1_800_000_000)[0]["text"] == "You said this result is wrong."


def test_feedback_nobody_knows_or_with_no_time_is_left_out():
    assert why.steps_of([], [], [say("a_new_signal")], now=1_800_000_000) == []
    assert why.steps_of([], [], [say("thumbs_down", reason="a_new_reason", amends="fb-1")], now=1_800_000_000) == []
    assert why.steps_of([], [], [say("done", ts="yesterday")], now=1_800_000_000) == []


def test_a_send_is_said_once_by_the_task_and_a_change_once_by_the_ledger():
    at = _epoch("2026-11-20T10:00:00Z")
    sent = ev("task", at + 1, "td-1", state="open", origin="work-queue", mode="assist")
    steps = why.steps_of([sent], [], [say("send"), say("send_handsoff"), say("done")], now=at + 100)
    assert sorted(s["text"] for s in steps if "agent" in s["text"]) == [
        "You sent it to an agent for a first pass. It became task td-1.",
        "You sent it to an agent, hands-off."], "one task: one tap is the task, and the other made nothing, so it is shown"
    # with no task record, what you pressed is still said
    assert why.steps_of([], [], [say("send")], now=at + 100)[0]["text"] == "You sent it to an agent for a first pass."


def _epoch(stamp):
    from datetime import datetime, timezone
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def test_a_tap_is_dropped_only_when_it_pairs_with_a_change_so_archive_undo_done_and_clear_show_the_last_undo():
    at = _epoch("2026-11-20T10:00:00Z")
    taps = [say("archive", ts="2026-11-20T10:00:01Z", id="fb-" + "1" * 16), say("undo", ts="2026-11-20T10:01:00Z", id="fb-" + "2" * 16),
            say("done", ts="2026-11-20T10:02:00Z", id="fb-" + "3" * 16), say("undo", ts="2026-11-20T10:03:00Z", id="fb-" + "4" * 16)]
    ledger = [effect("gmail.archive", t=at, finished_t=at + 1), effect("gmail.unarchive", id="ef-" + "1" * 16, t=at + 59, finished_t=at + 60,
                                                                        undoes="ef-" + "0" * 16)]
    steps = why.steps_of([], ledger, taps, now=at + 1000)
    assert [s["text"] for s in steps] == ["Archived in Gmail, because you pressed the button.",
                                         "Moved back to your Gmail inbox, because you pressed the button. This undid the earlier archive.",
                                         "You marked it done.", "You undid your last change on it."]


def test_two_taps_for_one_change_show_the_second_and_a_tap_far_from_the_change_is_not_paired_with_it():
    at = _epoch("2026-11-20T10:00:00Z")
    two = [say("archive", ts="2026-11-20T10:00:01Z"), say("archive", ts="2026-11-20T10:00:02Z", id="fb-" + "1" * 16)]
    steps = why.steps_of([], [effect("gmail.archive", t=at, finished_t=at + 1)], two, now=at + 100)
    assert [s["text"] for s in steps].count("You archived it.") == 1
    far = why.steps_of([], [effect("gmail.archive", t=at, finished_t=at + 1)], [say("archive", ts="2026-11-20T11:00:00Z")], now=at + 4000)
    assert [s["text"] for s in far].count("You archived it.") == 1


def test_the_steps_are_oldest_first_across_all_three_records():
    steps = why.steps_of(
        [ev("task", 30, "td-1", state="done", prev_state="open"), ev("check", 40, "td-1", name="pr-merged")],
        [effect("gmail.archive", t=50, finished_t=51)],
        [say("done", ts="1970-01-01T00:00:20Z"), say("thumbs_down", ts="1970-01-01T00:01:00Z")], first=10, now=100)
    assert [s["at"] for s in steps] == [10, 20, 30, 40, 51, 60]
    assert [s["kind"] for s in steps] == ["first_seen", "feedback", "task", "check", "effect", "feedback"]


# --- steps that repeat --------------------------------------------------------------------------------------------

def test_sixty_failed_starts_in_a_row_are_one_step_with_the_first_time_the_count_and_the_last_time():
    fails = [ev("dispatch", 100 + n, "td-1", outcome="failed", reason="session_tool_down") for n in range(60)]
    steps = why.steps_of(fails, now=NOW)
    assert len(steps) == 1
    assert steps[0] == {"at": 100.0, "kind": "start_failed", "count": 60, "last": 159.0,
                        "text": "Assistant tried to start an agent 60 times and couldn't: cmux didn't answer. It will try again by itself."}


def test_a_different_step_in_between_ends_the_run_and_any_identical_steps_collapse_not_only_starts():
    fail = lambda n: ev("dispatch", n, "td-1", outcome="failed", reason="no_workspace")
    steps = why.steps_of([fail(1), fail(2), ev("check", 3, "td-1", name="pr-merged"), fail(4)], now=NOW)
    assert [(s["kind"], s.get("count")) for s in steps] == [("start_failed", 2), ("check", None), ("start_failed", None)]
    assert steps[2]["text"] == "Assistant tried to start an agent and couldn't: cmux couldn't open a workspace for it. It will try again by itself."
    different = why.steps_of([fail(1), ev("dispatch", 2, "td-1", outcome="failed", reason="session_tool_down")], now=NOW)
    assert [s.get("count") for s in different] == [None, None], "two failures for different reasons are two steps"
    twice = why.steps_of([ev("check", 1, "td-1", name="pr-merged"), ev("check", 2, "td-1", name="pr-merged")], now=NOW)
    assert twice == [{"at": 1.0, "kind": "check", "count": 2, "last": 2.0,
                      "text": "Assistant checked the result: the pull request is merged. This happened 2 times."}]
    mixed = why.steps_of([ev("dispatch", 1, "td-1", outcome="failed", reason="todo_not_marked"),
                          ev("dispatch", 2, "td-1", outcome="failed", reason="todo_not_marked")], now=NOW)
    assert mixed[0]["text"].endswith("it may start a second one by itself. This happened 2 times.")


def test_a_tap_pairs_with_a_change_that_started_before_it_and_finished_after_it_give_or_take_five_seconds():
    at = _epoch("2026-11-20T10:00:00Z")
    change = effect("gmail.archive", t=at, finished_t=at + 20)  # a slow Gmail call: the tap is recorded when it returns

    def shown(tap_at, **kw):
        from datetime import datetime, timezone
        stamp = datetime.fromtimestamp(tap_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        steps = why.steps_of([], [change], [say("archive", ts=stamp)], now=at + 1000)
        return [s["text"] for s in steps].count("You archived it.")
    assert shown(at - 5) == 0 and shown(at - 6) == 1, "five seconds before the change started"
    assert shown(at + 13) == 0, "while it was still running"
    assert shown(at + 20 + 5) == 0 and shown(at + 20 + 6) == 1, "five seconds after it finished"
    assert shown(at + 20 + 60) == 1, "a minute later is not the same tap"


def test_a_send_pairs_with_its_task_give_or_take_five_seconds():
    at = _epoch("2026-11-20T10:00:10Z")
    task = ev("task", at, "td-1", state="open", origin="work-queue", mode="assist")
    kept = lambda stamp: [s["text"] for s in why.steps_of([task], [], [say("send", ts=stamp)], now=at + 1000)].count(
        "You sent it to an agent for a first pass.")
    assert kept("2026-11-20T10:00:15Z") == 0 and kept("2026-11-20T10:00:16Z") == 1
    assert kept("2026-11-20T10:00:05Z") == 0 and kept("2026-11-20T10:00:04Z") == 1


# --- the reader -------------------------------------------------------------------------------------------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ASSISTANT_TELEMETRY_STRICT", raising=False)
    (tmp_path / ".assistant").mkdir()
    feedback.forget()
    return tmp_path


def test_a_trace_that_is_not_one_gets_none_without_touching_a_record(home):
    for bad in ("", "nope", None, 7, "tr-" + "AB" * 8):
        assert why.read(bad) == why.empty("none")
    assert why.empty("none")["message"] == "Assistant has no record for this yet. It starts one at the next refresh."
    assert not (home / ".assistant/telemetry").exists()


def test_a_row_with_an_id_and_nothing_recorded_says_so_in_its_own_words_and_a_row_from_before_says_that(home):
    answer = why.read(TRACE, first=None)
    assert (answer["state"], answer["steps"], answer["message"]) == (
        "none", [], "Nothing has been recorded about this since Assistant started keeping this record.")
    assert answer["note"] == why.BEFORE_RECORDS == (
        "This row was already here when Assistant started keeping this record, so earlier steps aren't shown.")
    known = why.read(TRACE, first=NOW)
    assert (known["state"], [s["text"] for s in known["steps"]], known["note"]) == (
        "ok", ["Assistant first saw this."], "")
    assert known["footer"] == "This is everything Assistant has recorded about this item. The record stays on this Mac."


def test_a_result_with_no_row_does_not_say_the_row_was_here_before_the_record(home):
    assert why.read(TRACE, first=None, row=False)["note"] == ""
    assert why.read(TRACE, first=None, row=True)["note"] == why.BEFORE_RECORDS


def test_a_full_read_gathers_the_three_records_and_leaves_the_telemetry_copies_out(home):
    telemetry.emit("triage_verdict", TRACE, "row:" + "1" * 16, "work-queue", verdict="you", lane="do_first", source="github")
    telemetry.emit("task", TRACE, "td-3", "work-queue", state="open", origin="work-queue", mode="assist")
    telemetry.emit("effect", TRACE, "ef-" + "2" * 16, "work-queue", action="gmail.archive", outcome="done", ok=True)
    e = effects.begin("gmail.archive", {"account": "me@example.com", "thread": "t1"},
                      {"kind": "tap", "ref": "/api/gmail", "at": "2026-11-02T10:00:10Z"}, trace=TRACE)
    effects.finish(e, "done", True)
    feedback.record("done", "row:" + "1" * 16, "row", "work-queue", trace=TRACE)
    feedback.emit_pending()
    answer = why.read(TRACE, first=NOW)
    assert answer["state"] == "ok" and answer["more"] == 0 and answer["left_out"] == ""
    assert [s["kind"] for s in answer["steps"]][0] == "first_seen"
    assert sorted(s["text"] for s in answer["steps"]) == sorted([
        "Assistant first saw this, in GitHub.", "The model sorted it into Do first and suggested you do it yourself.",
        "You sent it to an agent for a first pass. It became task td-3.",
        "Archived in Gmail, because you pressed the button.", "You marked it done."])


def test_only_the_newest_fifty_steps_are_shown_and_the_earlier_ones_are_counted(home):
    for n in range(60):
        telemetry.emit("task", TRACE, "td-1", "work-queue", state="done" if n % 2 else "blocked", prev_state="open")
    answer = why.read(TRACE)
    assert len(answer["steps"]) == 50 and answer["more"] == 10
    assert answer["left_out"] == "10 earlier steps aren't shown here."
    assert [s["at"] for s in answer["steps"]] == sorted(s["at"] for s in answer["steps"])
    everything = telemetry.events(trace=TRACE)
    assert answer["steps"][-1]["at"] == round(everything[-1]["ts"], 3), "the newest ones are the ones kept"
    assert answer["steps"][0]["at"] == round(everything[10]["ts"], 3)


def test_the_count_of_what_isnt_shown_is_singular_for_one_and_never_counts_records_with_no_sentence(home):
    assert why.answer("ok", more=1)["left_out"] == "1 earlier step isn't shown here."
    assert why.answer("ok", more=2, floor=True)["left_out"] == "At least 2 earlier steps aren't shown here."
    assert why.answer("ok", more=0, floor=True)["left_out"] == "Earlier steps may not be shown here."
    assert why.answer("ok")["left_out"] == ""
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="open", prev_state="done")
    telemetry.emit("job_run", TRACE, "", "pulse", job="pulse", outcome="done", ok=True)
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="vanished", prev_state="open")
    answer = why.read(TRACE)
    assert [s["text"] for s in answer["steps"]] == ["The task was queued to start again."]
    assert answer["more"] == 0 and answer["left_out"] == ""


def test_a_read_that_stopped_at_its_limit_says_at_least_and_the_limits_are_the_ones_written_here(home):
    for n in range(450):
        telemetry.emit("task", TRACE, "td-1", "work-queue", state="done" if n % 2 else "blocked", prev_state="open")
    answer = why.read(TRACE)
    assert why.EVENTS_READ == 400 and why.EFFECTS_READ == 100 and why.FEEDBACK_READ == 100 and why.SHOWN == 50
    assert answer["more"] == 350 and answer["left_out"] == "At least 350 earlier steps aren't shown here."


def test_a_read_that_was_cut_says_so_in_its_footer_and_a_run_that_reaches_the_oldest_record_is_a_floor(home):
    for _ in range(450):
        telemetry.emit("dispatch", TRACE, "td-1", "pulse", outcome="failed", ok=False, reason="session_tool_down")
    answer = why.read(TRACE, first=NOW)
    failed = [s for s in answer["steps"] if s["kind"] == "start_failed"]
    assert len(failed) == 1 and failed[0]["count"] == 400
    assert failed[0]["text"].startswith("Assistant tried to start an agent at least 400 times and couldn't: cmux didn't answer.")
    assert answer["footer"] == "Only the newest records were read, so older steps may be missing. The record stays on this Mac."
    assert "This is everything" not in answer["footer"]


def test_a_run_that_began_after_the_oldest_record_read_has_an_exact_count_and_a_read_that_was_not_cut_says_everything(home):
    fails = [ev("dispatch", 100 + n, "td-1", outcome="failed", reason="session_tool_down") for n in range(3)]
    early = ev("check", 50, "td-1", name="pr-merged")
    steps = why.steps_of([early] + fails, now=NOW, cuts={"events": 50})
    assert [s.get("count") for s in steps] == [None, 3] and steps[1]["text"].startswith("Assistant tried to start an agent 3 times")
    at_floor = why.steps_of(fails, now=NOW, cuts={"events": 100})
    assert at_floor[0]["text"].startswith("Assistant tried to start an agent at least 3 times")
    twice = why.steps_of([ev("check", 1, "td-1", name="pr-merged"), ev("check", 2, "td-1", name="pr-merged")], now=NOW, cuts={"events": 1})
    assert twice[0]["text"].endswith("This happened at least 2 times.")
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="done", prev_state="open")
    assert why.read(TRACE)["footer"].startswith("This is everything")


def test_each_record_is_judged_against_its_own_cut_so_two_records_cut_at_different_depths_each_get_the_right_count():
    fails = [ev("dispatch", 100 + n, "td-1", outcome="failed", reason="session_tool_down") for n in range(3)]
    archives = [effect("gmail.archive", id="ef-%016d" % n, t=200 + n, finished_t=200 + n) for n in range(3)]

    def counts(cuts):
        steps = why.steps_of(fails, archives, now=NOW, cuts=cuts)
        return [s["text"] for s in steps if s["kind"] in ("start_failed", "effect")]
    sooner = counts({"events": 100, "effects": 150})  # telemetry got back to its first record; the ledger started well before
    assert sooner[0].startswith("Assistant tried to start an agent at least 3 times") and sooner[1].endswith("This happened 3 times.")
    later = counts({"events": 50, "effects": 200})  # the other way round
    assert later[0].startswith("Assistant tried to start an agent 3 times") and later[1].endswith("This happened at least 3 times.")
    assert [t.endswith("This happened 3 times.") for t in counts({})[1:]] == [True]


def test_the_ledgers_cut_is_the_time_its_steps_are_given_which_is_when_the_change_finished(home, monkeypatch):
    clock = iter(range(1_795_000_000, 1_795_000_900, 10))
    monkeypatch.setattr(effects, "_now", lambda: float(next(clock)))
    for n in range(5):
        e = effects.begin("gmail.archive", {"account": "me@example.com", "thread": "t%d" % n},
                          {"kind": "tap", "ref": "/api/gmail", "at": "2026-11-02T10:00:10Z"}, trace=TRACE)
        effects.finish(e, "done", True)
    monkeypatch.setattr(why, "EFFECTS_READ", 3)
    answer = why.read(TRACE, now=1_795_000_900)
    (run,) = [s for s in answer["steps"] if s["kind"] == "effect"]
    assert run["count"] == 3 and run["text"].endswith("This happened at least 3 times.")
    assert answer["footer"].startswith("Only the newest records were read")


def test_a_feedback_file_read_to_its_limit_is_cut_at_its_own_oldest_record(home, monkeypatch):
    for _ in range(4):
        feedback.record("done", "row:" + "1" * 16, "row", "work-queue", trace=TRACE)
    feedback.emit_pending()
    monkeypatch.setattr(why, "FEEDBACK_READ", 3)
    cut = why.read(TRACE)
    (run,) = [s for s in cut["steps"] if s["kind"] == "feedback"]
    assert run["count"] == 3 and run["text"].endswith("This happened at least 3 times.")
    monkeypatch.setattr(why, "FEEDBACK_READ", 100)
    (whole,) = [s for s in why.read(TRACE)["steps"] if s["kind"] == "feedback"]
    assert whole["count"] == 4 and whole["text"].endswith("This happened 4 times.")


def test_a_feedback_read_that_hit_its_limit_is_cut_even_when_its_oldest_time_cannot_be_read(home, monkeypatch):
    folder = home / ".assistant/feedback"
    folder.mkdir(parents=True)
    lines = [json.dumps({"id": "fb-%016x" % n, "ts": "not a time", "signal": "done", "kind": "row", "trace": TRACE}) for n in range(3)]
    (folder / "feedback.jsonl").write_text("\n".join(lines) + "\n")
    feedback.forget()
    monkeypatch.setattr(why, "FEEDBACK_READ", 3)
    answer = why.read(TRACE, first=NOW)
    assert answer["footer"] == "Only the newest records were read, so older steps may be missing. The record stays on this Mac."
    monkeypatch.setattr(why, "FEEDBACK_READ", 100)
    assert why.read(TRACE, first=NOW)["footer"].startswith("This is everything")


def test_a_store_that_is_there_but_cant_be_read_is_unreadable_and_never_nothing_recorded(home):
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="done", prev_state="open")
    path = home / ".assistant/telemetry/telemetry.db"
    path.write_bytes(b"not a database at all, just text" * 40)
    answer = why.read(TRACE, first=NOW)
    assert answer["state"] == "unreadable"
    assert answer["message"] == "Assistant can't read its record right now. Nothing is lost; try again in a minute."
    assert [s["text"] for s in answer["steps"]] == ["Assistant first saw this."], "what could be read is still shown"
    assert answer["footer"] == "Some of it couldn't be read, so this may be missing steps. The record stays on this Mac."


def test_a_ledger_that_cant_be_read_makes_the_answer_unreadable_and_a_ledger_not_made_yet_does_not(home):
    path = home / ".assistant/effects/effects.jsonl"
    assert why.read(TRACE, first=NOW)["state"] == "ok", "no ledger yet: nothing recorded, and nothing wrong"
    e = effects.begin("gmail.archive", {"account": "me@example.com", "thread": "t1"},
                      {"kind": "tap", "ref": "/api/gmail", "at": "2026-11-02T10:00:10Z"}, trace=TRACE)
    effects.finish(e, "done", True)
    assert [s["kind"] for s in why.read(TRACE, first=NOW)["steps"]] == ["first_seen", "effect"]
    effects._forget()
    path.chmod(0)
    try:
        answer = why.read(TRACE, first=NOW)
        assert answer["state"] == "unreadable" and "Some of it couldn't be read" in answer["footer"]
        assert [s["kind"] for s in answer["steps"]] == ["first_seen"]
    finally:
        path.chmod(0o600)


def test_a_feedback_file_that_cant_be_read_makes_the_answer_unreadable_and_one_not_made_yet_does_not(home):
    assert why.read(TRACE, first=NOW)["state"] == "ok"
    feedback.record("done", "row:" + "1" * 16, "row", "work-queue", trace=TRACE)
    feedback.emit_pending()
    path = home / ".assistant/feedback/feedback.jsonl"
    assert [s["kind"] for s in why.read(TRACE, first=NOW)["steps"]] == ["first_seen", "feedback"]
    feedback.forget()
    path.chmod(0)
    try:
        answer = why.read(TRACE)
        assert (answer["state"], answer["steps"]) == ("unreadable", []), "never 'nothing has been recorded'"
        assert answer["message"] == why.UNREADABLE
    finally:
        path.chmod(0o600)


def test_readable_is_true_for_a_missing_file_and_false_for_one_that_is_there_and_cant_be_read(home):
    assert effects.readable() is True and feedback.readable() is True
    effects.begin("gmail.archive", {"account": "me@example.com", "thread": "t1"},
                  {"kind": "tap", "ref": "/api/gmail", "at": "2026-11-02T10:00:10Z"})
    feedback.record("done", "row:" + "1" * 16, "row", "work-queue")
    assert effects.readable() is True and feedback.readable() is True
    effects._forget()
    feedback.forget()
    for path in (home / ".assistant/effects/effects.jsonl", home / ".assistant/feedback/feedback.jsonl"):
        path.chmod(0)
    try:
        assert effects.readable() is False and feedback.readable() is False
    finally:
        for path in (home / ".assistant/effects/effects.jsonl", home / ".assistant/feedback/feedback.jsonl"):
            path.chmod(0o600)


@pytest.mark.parametrize("broken", ["telemetry", "effects", "feedback"])
def test_a_record_that_cannot_be_loaded_makes_the_answer_unreadable_and_not_an_error(home, monkeypatch, broken):
    import assistant
    monkeypatch.delattr(assistant, broken, raising=False)  # a `from assistant import x` finds an attribute before it looks
    monkeypatch.setitem(sys.modules, "assistant." + broken, None)
    answer = why.read(TRACE, first=NOW)
    assert answer["state"] == "unreadable" and answer["message"] == why.UNREADABLE
    assert answer["steps"][0]["text"] == "Assistant first saw this."


def test_a_read_that_fails_in_a_way_nobody_planned_for_is_unreadable_too(home, monkeypatch):
    monkeypatch.setattr(why, "_read", lambda *a: 1 / 0)
    assert why.read(TRACE) == why.empty("unreadable")


def test_every_record_is_read_with_a_limit_in_one_connection_and_reading_writes_nothing(home, monkeypatch):
    seen = {}
    real = telemetry.read_trace
    monkeypatch.setattr(telemetry, "read_trace", lambda trace, limit: (seen.setdefault("events", (trace, limit)), real(trace, limit))[1])
    monkeypatch.setattr(telemetry, "events", lambda **kw: pytest.fail("one read, from one connection"))
    monkeypatch.setattr(effects, "history", lambda **kw: seen.setdefault("effects", kw) and [])
    monkeypatch.setattr(feedback, "recent", lambda **kw: seen.setdefault("feedback", kw) and [])
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="done", prev_state="open")
    before = sorted(str(p) for p in home.rglob("*"))
    why.read(TRACE)
    assert seen["events"] == (TRACE, 400)
    assert seen["effects"]["limit"] == 100 and seen["feedback"]["limit"] == 100
    assert sorted(str(p) for p in home.rglob("*")) == before


# --- the telemetry read that tells "nothing" from "can't read" ---------------------------------------------------

def test_read_trace_tells_each_case_apart_and_events_still_gives_an_empty_list_for_all_of_them(home):
    folder = home / ".assistant/telemetry"
    assert telemetry.read_trace(TRACE) == ("missing", []) and telemetry.events() == []
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="done", prev_state="open")
    telemetry.emit("task", "tr-" + "cd" * 8, "td-2", "work-queue", state="done", prev_state="open")
    state, found = telemetry.read_trace(TRACE)
    assert state == "ok" and [r["subject"] for r in found] == ["td-1"] and len(telemetry.events()) == 2
    assert found == telemetry.events(trace=TRACE, newest_first=True), "the same records, in the same shape and order"
    assert telemetry.read_trace("tr-" + "ef" * 8) == ("ok", []), "a trace with nothing recorded is ok and empty"
    assert telemetry.read_trace(7)[0] == "ok" and telemetry.read_trace(TRACE, limit=0)[1] != []
    db = folder / "telemetry.db"
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA user_version=999")
    conn.commit()
    conn.close()
    assert telemetry.read_trace(TRACE) == ("newer", []) and telemetry.events() == []
    db.unlink()
    for suffix in ("-wal", "-shm"):
        (folder / ("telemetry.db" + suffix)).unlink(missing_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("PRAGMA application_id=12345")
    conn.execute("CREATE TABLE events (x)")
    conn.commit()
    conn.close()
    assert telemetry.read_trace(TRACE) == ("foreign", []) and telemetry.events() == []
    db.write_bytes(b"garbage" * 100)
    assert telemetry.read_trace(TRACE) == ("unreadable", []) and telemetry.events() == []
    db.unlink()
    db.write_bytes(b"")
    assert telemetry.read_trace(TRACE) == ("missing", []), "a store with no records table yet has nothing recorded"


def test_a_store_that_stays_busy_is_unreadable_not_empty(home):
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="done", prev_state="open")
    holder = sqlite3.connect(str(home / ".assistant/telemetry/telemetry.db"), isolation_level=None)
    holder.execute("PRAGMA locking_mode=EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        assert telemetry.read_trace(TRACE) == ("unreadable", [])
    finally:
        holder.close()


def test_read_trace_cannot_write_and_never_raises(home, monkeypatch):
    telemetry.emit("task", TRACE, "td-1", "work-queue", state="done", prev_state="open")
    seen = []
    real = sqlite3.connect

    class Spy:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            seen.append(sql)
            return self.conn.execute(sql, *args)

        def close(self):
            self.conn.close()
    monkeypatch.setattr(telemetry, "_connect", lambda create=True: Spy(real(str(home / ".assistant/telemetry/telemetry.db"))))
    assert telemetry.read_trace(TRACE)[0] == "ok" and seen[0] == "PRAGMA query_only=ON"
    monkeypatch.setattr(telemetry, "_connect", lambda create=True: 1 / 0)
    assert telemetry.read_trace(TRACE) == ("unreadable", [])


# --- when a row was first seen -----------------------------------------------------------------------------------

def test_a_row_made_now_has_a_first_time_and_an_older_file_loads_without_one(tmp_path, monkeypatch):
    monkeypatch.setenv("WQ_DATA", str(tmp_path))
    monkeypatch.setattr(traces, "now", lambda: NOW)
    key = "https://github.com/o/r/pull/1"
    traces.stamp([[key]], "2026-11-20")
    assert traces.first_seen(key) == NOW and json.loads(traces.path().read_text())[key]["first"] == NOW
    traces.path().write_text(json.dumps({"https://old": {"trace": TRACE, "seen": "2026-11-20"}, "https://bare": TRACE,
                                         "https://odd": {"trace": TRACE, "seen": "2026-11-20", "first": "soon"},
                                         "https://neg": {"trace": TRACE, "seen": "2026-11-20", "first": -4},
                                         "https://flag": {"trace": TRACE, "seen": "2026-11-20", "first": True}}))
    assert [traces.first_seen(k) for k in ("https://old", "https://bare", "https://odd", "https://neg", "https://flag",
                                           "https://missing")] == [None] * 6
    traces.stamp([["https://old"]], "2026-11-21")
    assert "first" not in json.loads(traces.path().read_text())["https://old"], "an old row is not given a time it didn't have"


def test_a_first_time_survives_every_later_write_and_pruning_and_a_new_key_in_the_group_takes_it(tmp_path, monkeypatch):
    monkeypatch.setenv("WQ_DATA", str(tmp_path))
    clock = iter(range(1_700_000_000, 1_700_000_100))
    monkeypatch.setattr(traces, "now", lambda: float(next(clock)))
    key, other = "https://x/1", "https://x/2"
    traces.stamp([[key]], "2026-11-01")
    made = traces.first_seen(key)
    traces.stamp([[key, other]], "2026-11-02")
    traces.stamp([[key, other], ["https://x/3"]], "2026-11-03")
    assert traces.first_seen(key) == made and traces.first_seen(other) == made
    assert traces.first_seen("https://x/3") > made
    traces.trace_for(key)
    traces.prune({k: v for k, v in json.loads(traces.path().read_text()).items()}, "2026-11-04", set())
    assert traces.first_seen(key) == made
    assert traces.trace_for("https://x/new") and traces.first_seen("https://x/new") > made, "a send makes one too"


def test_a_row_given_the_id_a_sent_entry_holds_has_no_first_time(tmp_path, monkeypatch):
    monkeypatch.setenv("WQ_DATA", str(tmp_path))
    monkeypatch.setattr(traces, "now", lambda: NOW)
    (tmp_path / "queued.json").write_text(json.dumps({"https://x/1": {"id": "td-1", "trace": TRACE}}))
    traces.stamp([["https://x/1"]], "2026-11-01")
    assert traces.lookup("https://x/1") == TRACE and traces.first_seen("https://x/1") is None
    assert traces.trace_for("https://x/9", known=TRACE) == TRACE and traces.first_seen("https://x/9") is None


def test_an_unreadable_registry_has_no_first_time(tmp_path, monkeypatch):
    monkeypatch.setenv("WQ_DATA", str(tmp_path))
    traces.path().mkdir(parents=True)
    assert traces.first_seen("https://x") is None


def test_a_key_joining_an_id_takes_the_earliest_first_time_its_group_holds(tmp_path, monkeypatch):
    monkeypatch.setenv("WQ_DATA", str(tmp_path))
    monkeypatch.setattr(traces, "now", lambda: NOW)
    traces.path().write_text(json.dumps({"https://a": {"trace": TRACE, "seen": "2026-11-20", "first": 200.0},
                                         "https://b": {"trace": TRACE, "seen": "2026-11-20", "first": 100.0}}))
    traces.stamp([["https://a", "https://b", "https://c"]], "2026-11-21")
    assert [traces.first_seen(k) for k in ("https://a", "https://b", "https://c")] == [200.0, 100.0, 100.0]


def test_no_sentence_about_a_failed_start_talks_about_rounds():
    said = list(why.START_FAILED.values()) + [why.PARKED_HOW, why.RETRY, why._dispatch(ev("dispatch", NOW, "td-1", outcome="failed"))]
    assert not [t for t in said if "round" in t], said


# --- typing into a session ---------------------------------------------------------------------------------------

def typing(source, outcome="done", t=NOW, task="td-1", **kw):
    target = {"source": source, "session": "workspace:1000010007", **({"task": task} if task else {})}
    return {"id": "ef-%016x" % (abs(hash((source, t, task))) % 16 ** 16), "class": "session.type", "target": target,
            "authorized_by": {"kind": "owner_flag"}, "t": t, "finished_t": t + 1, "outcome": outcome, "verified": outcome == "done",
            "error": "", "undoes": "", **kw}


def start(ts=NOW + 5, **fields):
    return ev("dispatch", ts, "td-1", **{"outcome": "done", "ok": True, "confirmed": True, **fields})


def story(events, effects, now=NOW + 1000):
    return [s["text"] for s in why.steps_of(events, effects, now=now)]


def test_a_start_that_typed_the_trust_answer_and_the_instruction_is_one_step():
    assert story([start()], [typing("trust", t=NOW), typing("task", t=NOW + 2)]) == [
        "Assistant started an agent on it and typed the task's instruction into the new session."]
    assert story([start()], [typing("task", t=NOW + 2)]) == [
        "Assistant started an agent on it and typed the task's instruction into the new session."]


def test_an_instruction_the_ledger_could_not_confirm_is_said_once_whichever_record_could_not_tell():
    unsure = "Assistant started an agent on it and typed the task's instruction, but couldn't tell if the session received it. Look at the session to check."
    assert story([start()], [typing("trust", t=NOW), typing("task", "unknown", t=NOW + 2)]) == [unsure]
    assert story([start(confirmed=False)], [typing("task", "unknown", t=NOW + 2)]) == [unsure]
    assert story([start(confirmed=False)], [typing("task", "done", t=NOW + 2)]) == [unsure]
    assert story([start(confirmed=False)], []) == [
        "Assistant started an agent on it. It couldn't confirm the session got the instruction. Look at the session to check."]


def test_a_start_with_only_the_trust_answer_typed_says_the_plain_start_and_hides_nothing_that_belongs_to_another():
    assert story([start()], [typing("trust", t=NOW)]) == ["Assistant started an agent on it."]
    other = typing("task", t=NOW + 2, task="td-9")
    assert story([start()], [other]) == ["Assistant typed the task's instruction into its session.", "Assistant started an agent on it."]


BLOCKED = ('The task is marked blocked. To run it again, close the workspace it opened and press "Queue to start" '
           "on task td-1 on the Tasks tab of the Assistant dashboard.")
WS = "workspace:1000010007"
REFUSED_TEXT = "cmux refused the instruction, so nothing was typed. "


def test_two_starts_of_one_task_each_keep_their_own_typings_one_to_one():
    first = start(ts=NOW + 5, outcome="failed", ok=False, reason="session_refused_text", workspace=WS)
    second = start(ts=NOW + 200)
    effects_ = [typing("task", "failed", t=NOW + 2), typing("trust", t=NOW + 150), typing("task", t=NOW + 152)]
    assert story([first, second], effects_) == [
        REFUSED_TEXT + BLOCKED, "Assistant started an agent on it and typed the task's instruction into the new session."]
    twice = story([start()], [typing("task", t=NOW + 1), typing("task", t=NOW + 2)])
    assert twice == ["Assistant typed the task's instruction into its session.",
                     "Assistant started an agent on it and typed the task's instruction into the new session."], "a start takes one typing of each source"


def test_a_failed_start_absorbs_a_typing_only_when_its_own_sentence_says_what_became_of_it():
    refused = start(outcome="failed", ok=False, reason="session_refused_text", workspace=WS)
    assert story([refused], [typing("task", "failed", t=NOW + 2)]) == [REFUSED_TEXT + BLOCKED]
    assert story([refused], [typing("trust", t=NOW), typing("task", "failed", t=NOW + 2)]) == [
        "Assistant answered the new session's folder-trust question.", REFUSED_TEXT + BLOCKED], "the trust answer was typed and is not mentioned"
    blocked = start(outcome="failed", ok=False, reason="typing_refused", workspace=WS)
    assert story([blocked], [typing("task", "failed", t=NOW)]) == [
        "Assistant opened a session but wouldn't type the task's instruction into it, because it couldn't record what it types. " + BLOCKED]
    assert len(story([blocked], [typing("trust", t=NOW)])) == 2, "a trust answer that went out is not a refusal"
    assert len(story([blocked], [typing("trust", "failed", t=NOW)])) == 2, "the sentence is about the instruction, so a failed trust answer is shown"
    other = start(outcome="failed", ok=False, reason="other")
    assert len(story([other], [typing("task", "failed", t=NOW + 2)])) == 2, "a failure that says nothing about typing hides nothing"
    assert len(story([refused], [typing("trust", "failed", t=NOW)])) == 2, "that refusal is about the instruction, not the trust answer"


@pytest.mark.parametrize("reason", ["other", "session_not_ready", "todo_not_marked", "no_workspace", "session_tool_down", "no_surface"])
def test_a_failed_start_for_any_other_reason_shows_every_typing_it_does_not_mention(reason):
    failed = start(outcome="failed", ok=False, reason=reason)
    said = story([failed], [typing("trust", t=NOW), typing("task", t=NOW + 2)])
    assert "Assistant answered the new session's folder-trust question." in said
    assert "Assistant typed the task's instruction into its session." in said
    assert len(said) == 3
    refused_by_cmux = story([failed], [typing("task", "failed", t=NOW + 2)])
    assert "Assistant tried to type the task's instruction into its session, but it didn't go through." in refused_by_cmux


def test_a_refused_start_with_no_workspace_says_it_did_not_start_an_agent_only_when_no_typing_is_shown_for_it():
    refused = start(outcome="failed", ok=False, reason="typing_refused")
    assert story([refused], []) == ["Assistant couldn't record what it types, so it didn't start an agent. It will try again by itself."]
    said = story([refused], [typing("trust", t=NOW)])
    assert said == ["Assistant answered the new session's folder-trust question.",
                    "Assistant opened a session but didn't type the task's instruction into it, because it couldn't record what it types. "
                    "It will try again by itself."]
    assert not [t for t in said if "didn't start an agent" in t]
    far = story([refused], [typing("trust", t=NOW - 500)])
    assert far[-1].startswith("Assistant couldn't record what it types, so it didn't start an agent."), "a typing that is no part of this start"


def test_a_refusal_next_to_a_trust_answer_that_was_typed_says_it_was_the_instruction_that_was_not_typed():
    blocked = start(outcome="failed", ok=False, reason="typing_refused", workspace=WS)
    said = story([blocked], [typing("trust", t=NOW)])
    assert said[0] == "Assistant answered the new session's folder-trust question."
    assert said[1].startswith("Assistant opened a session but wouldn't type the task's instruction into it, because it couldn't record what it types.")
    assert "wouldn't type into it" not in said[1]


def test_a_refused_start_says_whether_the_task_was_blocked_and_what_to_do_and_names_the_task_only_when_it_has_an_id():
    parked = start(outcome="failed", ok=False, reason="session_refused_text", workspace=WS)
    assert story([parked], []) == [REFUSED_TEXT + BLOCKED]
    nameless = start(outcome="failed", ok=False, reason="session_refused_text", workspace=WS)
    nameless["subject"] = ""
    assert story([nameless], []) == [REFUSED_TEXT + BLOCKED.replace("on task td-1 on", "on the task on")]
    stays = start(outcome="failed", ok=False, reason="session_refused_text")
    assert story([stays], []) == [REFUSED_TEXT + "It will try again by itself."]
    typing_blocked = start(outcome="failed", ok=False, reason="typing_refused", workspace=WS)
    assert story([typing_blocked], []) == ["Assistant opened a session but wouldn't type the task's instruction into it, because it couldn't record what it types. " + BLOCKED]
    before_any_session = start(outcome="failed", ok=False, reason="typing_refused")
    assert story([before_any_session], []) == ["Assistant couldn't record what it types, so it didn't start an agent. It will try again by itself."]
    for text in story([parked, typing_blocked], []):
        assert "remove" not in text and "parked" not in text, "that advice is for a start whose session was not ready"


def test_a_typing_far_from_any_start_or_for_no_task_is_shown_on_its_own():
    assert story([start(ts=NOW + 500)], [typing("task", t=NOW)])[0] == "Assistant typed the task's instruction into its session."
    assert story([start(ts=NOW + 5)], [typing("task", t=NOW + 40, task=None)])[-1] == "Assistant typed the task's instruction into its session."
    assert story([start(ts=NOW)], [typing("task", t=NOW + 60)]) == ["Assistant started an agent on it.", "Assistant typed the task's instruction into its session."]
    assert len(story([start(ts=NOW + 125)], [typing("task", t=NOW)])) == 2, "more than the window before its start"


@pytest.mark.parametrize("source, said", [
    ("task", "Assistant typed the task's instruction into its session."),
    ("trust", "Assistant answered the new session's folder-trust question."),
    ("nudge:stranded", "Assistant nudged the session because it looked stalled."),
    ("cleanup", "Assistant typed /cleanup into the session."),
    ("merge", "Assistant asked the session to merge its pull request."),
    ("slack-message", "Assistant typed your Slack message into its session."),
    ("submit", "Assistant typed into an agent session."),
    ("boot", "Assistant typed into an agent session."),
    ("brand-new-source", "Assistant typed into an agent session."),
])
def test_a_typing_shown_on_its_own_says_what_it_was_by_where_it_came_from(source, said):
    assert story([], [typing(source, task=None)]) == [said]


@pytest.mark.parametrize("source, thing", [
    ("task", "the task's instruction into its session"), ("trust", "the new session's folder-trust question"),
    ("nudge:stranded", "the session because it looked stalled"), ("cleanup", "/cleanup into the session"),
    ("merge", "the session to merge its pull request"), ("slack-message", "your Slack message into its session"),
    ("brand-new", "into an agent session")])
def test_a_typing_that_failed_or_is_unknown_says_so_for_each_source(source, thing):
    failed = story([], [typing(source, "failed", task=None)])[0]
    unknown = story([], [typing(source, "unknown", task=None)])[0]
    assert failed.startswith("Assistant tried to ") and failed.endswith(f"{thing}, but it didn't go through.")
    assert unknown.startswith("Assistant ") and not unknown.startswith("Assistant tried") and unknown.endswith(
        "but couldn't tell if the session received it.")
    assert thing.split(" into ")[0].split(" the ")[-1][:6] in unknown


def test_a_typing_still_going_is_in_progress_and_one_with_no_result_that_is_stale_or_dated_ahead_is_not_said_to_have_been_typed():
    still = typing("cleanup", None, task=None, finished_t=None)
    assert story([], [still], now=NOW + 5) == ["Assistant is typing /cleanup into the session."]
    tried = "Assistant tried to type /cleanup into the session but didn't hear back, so it may or may not have gone through."
    assert story([], [still], now=NOW + why.IN_FLIGHT_SEC) == [tried]
    assert story([], [still], now=NOW - why.IN_FLIGHT_SEC) == [tried], "dated ahead of this Mac's clock"
    assert story([], [typing("cleanup", "unknown", task=None)]) == [
        "Assistant typed /cleanup into the session, but couldn't tell if the session received it."]


def test_only_a_typing_a_person_started_says_so_and_the_rest_name_no_allowance():
    for kind in ("owner_flag", "standing", "decision"):
        assert story([], [typing("nudge:stranded", task=None, authorized_by={"kind": kind})]) == [
            "Assistant nudged the session because it looked stalled."]
        assert story([], [typing("run-now", task=None, authorized_by={"kind": kind})]) == ["Assistant typed into an agent session."]
    for source in ("run-now", "restore", "cli"):
        assert story([], [typing(source, task=None, authorized_by={"kind": "tap"})]) == [
            "Assistant typed into an agent session, because you pressed the button."]
    assert story([], [typing("slack-message", task=None, authorized_by={"kind": "tap"})]) == [
        "Assistant typed your Slack message into its session."]


def test_a_source_the_ledger_holds_is_never_echoed():
    for source in ("task", "weird:source", "x" * 30, "<b>"):
        said = story([], [typing(source, task=None)])[0]
        assert source not in said or source == "task"


def test_every_source_session_effects_knows_that_a_start_or_a_window_names_has_its_own_sentence_or_the_general_one():
    from assistant import session_effects
    assert set(session_effects.WINDOWED_SOURCES) - {"pulse", "cli", "restore", "run-now", "boot", "clear"} <= set(why.TYPED)
    assert set(why.START_SOURCES) == {"task", "trust"}


def test_a_nudge_or_cleanup_for_a_task_is_never_taken_for_part_of_its_start():
    said = story([start()], [typing("nudge:stranded", t=NOW + 2), typing("cleanup", t=NOW + 3), typing("task", t=NOW + 1)])
    assert said == [
        "Assistant nudged the session because it looked stalled.", "Assistant typed /cleanup into the session.",
        "Assistant started an agent on it and typed the task's instruction into the new session."]


# --- a task's own panel ------------------------------------------------------------------------------------------

def made(origin, **fields):
    return one(ev("task", NOW, "td-12", state="open", origin=origin, **fields), for_task=True)


@pytest.mark.parametrize("origin, said", [
    ("manual", "This task was added by hand, or by an agent running one of your skills."),
    ("agent", "An agent, or one of Assistant's standing rules, added this task."),
    ("goal", "Assistant's goal planner added this task."),
    ("slack", "This task was made from a Slack message."),
    ("gmail", "This task was made from Gmail."),
    ("calendar", "This task was made from Calendar."),
    ("outlook", "This task was made from Outlook."),
    ("github", "This task was made from GitHub."),
    ("work-queue", "You sent a Work queue row to an agent for a first pass. It became this task."),
    (None, "This task was added by hand, or by an agent running one of your skills."),
    ("unheard-of", "This task was added by hand, or by an agent running one of your skills."),
])
def test_a_task_says_how_it_was_made_in_its_own_voice_with_no_row_it_was_made_for(origin, said):
    assert made(origin) == said
    assert "for it" not in said and "td-12" not in said


def test_every_origin_a_task_record_can_carry_has_its_own_true_sentence_or_shares_one_on_purpose():
    said = {origin: made(origin) for origin in telemetry.ORIGIN}
    assert len(said) == len(telemetry.ORIGIN) and all(said.values())
    assert said["manual"] == why.TASK_MADE_BY["manual"]  # a hand edit, the /todo skill and an unknown source: one sentence
    assert made("work-queue", mode="handsoff") == "You sent a Work queue row to an agent, hands-off. It became this task."


def test_the_creation_sentences_for_a_row_are_the_ones_they_always_were():
    assert one(ev("task", NOW, "td-12", state="open", origin="manual")) == "Task td-12 was made for it."
    assert one(ev("task", NOW, "td-12", state="open", origin="slack")) == "Task td-12 was made for it."
    assert one(ev("task", NOW, "td-12", state="open", origin="work-queue")) == \
        "You sent it to an agent for a first pass. It became task td-12."


def test_a_parked_start_tells_a_task_how_to_run_it_again_without_a_row_it_may_not_have():
    row = one(ev("dispatch", NOW, "td-1", outcome="failed", reason="session_not_ready", workspace="workspace:1000010013"))
    task = one(ev("dispatch", NOW, "td-1", outcome="failed", reason="session_not_ready", workspace="workspace:1000010013"),
               for_task=True)
    assert "send the row to an agent again." in row and task.endswith(why.TASK_PARKED_HOW)
    assert "remove this task" in task and "if it came from the Work queue" in task
    refused = one(ev("dispatch", NOW, "td-1", outcome="failed", reason="typing_refused", workspace="workspace:1000010013"),
                  for_task=True)
    assert refused.endswith('press "Queue to start" on this task on the Tasks tab of the Assistant dashboard.')
    assert "task td-1" in one(ev("dispatch", NOW, "td-1", outcome="failed", reason="typing_refused",
                                 workspace="workspace:1000010013"))


def test_a_task_with_nothing_recorded_says_so_in_its_own_words_and_a_row_keeps_its_own():
    assert why.empty("none", True)["message"] == "Assistant has nothing recorded about this task yet."
    assert why.empty("none")["message"] == why.NONE_YET and why.empty("none", False) == why.empty("none")
    assert why.empty("unreadable", True) == why.empty("unreadable")
    got = why.read(TRACE, task={"id": "td-1"}, current=False)
    assert (got["state"], got["message"], got["steps"]) == ("none", why.NOTHING_TASK, [])
    assert why.read("not-a-trace", task={}, current=False)["message"] == why.NOTHING_TASK
    assert why.read(TRACE)["message"] == why.NOTHING_SINCE  # a row's, as before


# Every state a task card can show, by the fields the card (render_todos_tab), "Queue to start" (dispatch_now) and the
# dispatcher (pick-open-todos.py) read, and what each says now.
WS = "workspace:1000010013"
STANDING_CASES = [
    # (the task's fields, the key of the sentence)
    ({"status": "open", "autoDispatch": True}, "auto"),
    ({"status": "open", "autoDispatch": True, "dispatchedAt": None, "dispatchedWs": None}, "auto"),
    ({"autoDispatch": True}, "auto"),  # no status: the card shows it as open
    ({"status": "open", "autoDispatch": None}, "ask"),
    ({"status": "open"}, "ask"),  # no setting: the card highlights Ask me
    ({"status": "open", "autoDispatch": False}, "off"),
    ({"status": "open", "autoDispatch": "yes"}, "auto"),  # the dispatcher treats anything but unset and false as on
    ({"status": "open", "autoDispatch": True, "dispatchedAt": "2026-11-20T00:00:00Z", "dispatchedWs": WS}, "in_workspace"),
    ({"status": "open", "autoDispatch": False, "dispatchedAt": "2026-11-20T00:00:00Z", "dispatchedWs": WS}, "in_workspace"),
    ({"status": "in-progress", "autoDispatch": True, "dispatchedAt": "2026-11-20T00:00:00Z", "dispatchedWs": WS}, "in_workspace"),
    ({"status": "in-progress", "dispatchedAt": "2026-11-20T00:00:00Z", "dispatchedWs": "?"}, "no_workspace"),
    ({"status": "in-progress", "dispatchedAt": "2026-11-20T00:00:00Z"}, "no_workspace"),
    ({"status": "open", "autoDispatch": True, "dispatchedAt": "2026-11-20T00:00:00Z"}, "no_workspace"),
    ({"status": "in-progress"}, "started"),
    ({"status": "in-progress", "autoDispatch": False}, "started"),
    ({"status": "blocked"}, "blocked"),
    ({"status": "blocked", "autoDispatch": True, "parkedBy": "typing_refused", "dispatchedAt": "x", "dispatchedWs": WS}, "blocked"),
    ({"status": "stale"}, "stale"),
    ({"status": "done"}, "done"),
    ({"status": "deferred"}, "deferred"),
    ({"status": "mystery"}, "unknown"),
    ({"status": None}, "unknown"),
    ({"status": ["x"]}, "unknown"),
]


@pytest.mark.parametrize("fields, key", STANDING_CASES)
def test_where_a_task_stands_now_is_one_last_step_from_its_own_fields(fields, key):
    step = why.standing(fields, NOW)
    assert step == {"at": NOW, "kind": "now", "text": why.STANDING[key].format(workspace=WS)}
    assert why.standing({**fields, "title": "T", "detail": "D", "statusReason": "R"}, NOW) == step


def test_each_state_has_its_own_true_words_and_the_two_that_wait_for_you_say_which_setting():
    texts = {key: why.standing(fields, NOW)["text"] for fields, key in STANDING_CASES}
    assert len(set(texts.values())) == len(texts) == len(why.STANDING)
    assert "Start automatically is on" in texts["auto"] and "when there is room for another session" in texts["auto"]
    assert "set to Ask me" in texts["ask"] and "Start automatically is off" in texts["off"]
    assert "only when you select Queue to start" in texts["ask"] and "only when you select Queue to start" in texts["off"]
    assert texts["in_workspace"] == f"An agent was started on it in {WS} and hasn't reported back."
    assert texts["blocked"].startswith("Marked blocked, so it needs you.")


def test_the_now_line_holds_fixed_words_and_a_workspace_id_and_nothing_a_task_says():
    hostile = {"status": "in-progress", "dispatchedAt": "MARKER-" + "1" * 8, "title": "MARKERTITLE", "detail": "MARKERDETAIL",
               "statusReason": "MARKERREASON", "dispatchedWs": "workspace:1000010013\nMARKERWS", "result": "MARKERRESULT"}
    text = why.standing(hostile, NOW)["text"]
    assert "MARKER" not in text and text == why.STANDING["no_workspace"]
    assert why.standing({"status": "blocked", "statusReason": "MARKERREASON"}, NOW)["text"] == why.STANDING["blocked"]
    for kind in (None, "td-1", 5, [], ()):
        assert why.standing(kind, NOW) is None


def test_a_standing_step_is_timed_now_by_the_clock_it_is_given_and_by_the_real_one_without():
    assert why.standing({}, NOW)["at"] == NOW
    assert abs(why.standing({})["at"] - time.time()) < 60


def test_read_ends_with_the_now_line_only_for_a_task_that_is_still_listed_and_never_changes_a_row_s_answer(monkeypatch):
    task = {"id": "td-1", "status": "open", "autoDispatch": False}
    with_now = why.read(TRACE, now=NOW, task=task)
    assert with_now["steps"] == [why.standing(task, NOW)] and with_now["message"] == why.NOTHING_TASK
    assert why.read(TRACE, now=NOW, task=task, current=False)["steps"] == []
    assert why.read(TRACE, now=NOW) == why.read(TRACE, now=NOW, task=None) and why.read(TRACE, now=NOW)["steps"] == []
    monkeypatch.setattr(why, "_read", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    broken = why.read(TRACE, now=NOW, task=task)
    assert broken["state"] == "unreadable" and broken["steps"] == [why.standing(task, NOW)]
