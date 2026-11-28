"""POST /why/<td-id> on the dashboard server, and the "Why?" button on a task card: Pro mode's answer to "what did
Assistant do with this task?", from the same records and sentences the Work queue page uses (`assistant.why`).

The server runs for real over a loopback socket, with HOME and every store under a tmp folder. In the default mode the
route does not exist and the page has no part of the feature.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
import types

import pytest

from assistant import effects, mode, feedback, pointers, telemetry, todostore, why
import test_dashboard_request_guard as guard
from test_dashboard_request_guard import calls, home, mod, send, server, token  # noqa: F401 - the guard test's fixtures

TOKEN_SHAPES = ["-".join(["xoxb", "1234567890", "abcdefghijklmnop"]), "_".join(["ghp", "A" * 36]),
                "".join(["AK", "IA", "IOSFODNN7EXAMPLE"]), "person@example.com", "/Users/someone/private/notes.txt"]
MARKERS = ["MARKERTITLE" + "9" * 4, "MARKERDETAIL" + "8" * 4, "MARKERSOURCE" + "7" * 4, "MARKERLINK" + "6" * 4,
           "MARKERRESULT" + "5" * 4, "MARKERREASON" + "4" * 4, "MARKERWORDS" + "3" * 4]
HEADERS = lambda: [("X-Assistant-Token", token())]  # noqa: E731


def go_pro(monkeypatch):
    monkeypatch.setattr(mode, "current", lambda: "pro")


def go_default(monkeypatch):
    monkeypatch.setattr(mode, "current", lambda: "default")


def write_tasks(home, items, completed=(), removed=()):
    (home / "todo.json").write_text(json.dumps({"items": list(items), "completed": list(completed),
                                                 "removed": list(removed)}))


def ask(server, td_id, headers=None):
    status, text, response = send(server, "POST", "/why/" + td_id, HEADERS() if headers is None else headers)
    return status, text, response


def answer(server, td_id):
    status, text, _ = ask(server, td_id)
    assert status == 200, (td_id, status, text)
    return json.loads(text)


def trail(trace, subject="td-41"):
    """A task that was sent from a row, started, failed once, started, and reported done."""
    telemetry.emit("task", trace, subject, "work-queue", state="open", origin="work-queue", mode="assist")
    telemetry.emit("dispatch", trace, subject, "pulse", outcome="failed", ok=False, reason="session_tool_down")
    telemetry.emit("dispatch", trace, subject, "pulse", outcome="done", ok=True, workspace="workspace:1000010013",
                   confirmed=True)
    telemetry.emit("task", trace, subject, "pulse", state="in-progress", prev_state="open")
    telemetry.emit("task", trace, subject, "cli", state="done", prev_state="in-progress")


STEPS = ["You sent a Work queue row to an agent for a first pass. It became this task.",
         "Assistant tried to start an agent and couldn't: cmux didn't answer. It will try again by itself.",
         "Assistant started an agent on it.", "The agent reported it finished."]


def test_a_task_with_a_trace_of_its_own_answers_every_step_oldest_first_and_nothing_else(server, monkeypatch):
    go_pro(monkeypatch)
    own = pointers.new_trace_id()
    write_tasks(server.home, [{"id": "td-41", "title": "T", "status": "done", "trace": own}])
    trail(own)
    got = answer(server, "td-41")
    assert got["state"] == "ok" and got["more"] == 0 and got["note"] == ""
    assert [s["text"] for s in got["steps"]] == STEPS + ["Marked done."]
    assert [s["kind"] for s in got["steps"]] == ["task", "start_failed", "started", "task", "now"]
    assert [s["at"] for s in got["steps"]] == sorted(s["at"] for s in got["steps"])
    assert set(got) == {"state", "steps", "more", "message", "left_out", "note", "footer"}
    assert "first_seen" not in {s["kind"] for s in got["steps"]}, "a task has no row that was first seen"
    assert got["steps"][:-1] == why.read(own, row=False, task={}, current=False)["steps"] and got["steps"][-1]["kind"] == "now"


def test_a_task_with_no_trace_of_its_own_answers_by_the_stand_in_the_pulse_will_stamp(server, monkeypatch):
    go_pro(monkeypatch)
    item = {"id": "td-41", "title": "T", "status": "open", "createdAt": "2026-11-01T00:00:00Z"}
    write_tasks(server.home, [item])
    trail(todostore.trace_of(item))
    assert [s["text"] for s in answer(server, "td-41")["steps"]] == STEPS + [why.STANDING["ask"]]


def test_a_task_in_completed_is_answered_without_a_now_line_and_one_in_removed_is_not_found(server, monkeypatch):
    go_pro(monkeypatch)
    own, gone = pointers.new_trace_id(), pointers.new_trace_id()
    write_tasks(server.home, [], completed=[{"id": "td-41", "trace": own}], removed=[{"id": "td-42", "trace": gone}])
    trail(own)
    trail(gone, "td-42")
    got = answer(server, "td-41")
    assert [s["text"] for s in got["steps"]] == STEPS and "now" not in {s["kind"] for s in got["steps"]}
    assert answer(server, "td-42") == why.empty("none", True)  # it has no card to ask from


@pytest.mark.parametrize("td_id", ["td-999", "x" * 70, "a%20b", "%00", "..%2F..%2Fetc%2Fpasswd", "td-1'--", "TD-1", "%C3%A9"])
def test_unknown_and_malformed_ids_all_get_the_same_none_answer_in_a_task_s_words(server, monkeypatch, td_id):
    go_pro(monkeypatch)
    write_tasks(server.home, [{"id": "td-1", "title": "recorded nothing", "status": "open"}])
    got = ask(server, td_id)
    assert got[0] == 200 and json.loads(got[1]) == why.empty("none", True)
    assert json.loads(got[1])["message"] == "Assistant has nothing recorded about this task yet."
    assert why.NONE_YET not in got[1], "nothing starts a record at a refresh for a task"


def test_a_task_that_exists_always_gets_its_now_line_even_when_nothing_else_is_recorded(server, monkeypatch):
    go_pro(monkeypatch)
    write_tasks(server.home, [{"id": "td-1", "status": "open", "autoDispatch": True}])
    got = answer(server, "td-1")
    assert got["state"] == "none" and got["message"] == why.NOTHING_TASK and got["footer"] == why.FOOTER
    assert [(s["kind"], s["text"]) for s in got["steps"]] == [("now", why.STANDING["auto"])]
    assert got != why.empty("none", True), "a task that exists is told apart from one that doesn't"


def test_a_malformed_id_is_answered_before_anything_is_read(server, monkeypatch):
    go_pro(monkeypatch)
    (server.home / "todo.json").write_text("{not json")  # reading it would give "unreadable"
    assert answer(server, "x" * 70) == why.empty("none", True) and answer(server, "a%20b") == why.empty("none", True)
    assert answer(server, "td-1") == why.empty("unreadable"), "a well-formed id does read it"


def test_a_known_task_whose_records_say_nothing_in_a_sentence_has_nothing_recorded_but_still_its_now_line(server, monkeypatch):
    go_pro(monkeypatch)
    own = pointers.new_trace_id()
    write_tasks(server.home, [{"id": "td-2", "trace": own, "status": "blocked", "statusReason": MARKERS[5]}])
    telemetry.emit("effect", own, "ef-" + "0" * 16, "work-queue", action="gmail.archive", outcome="done", ok=True)
    assert why.read(own, row=False)["message"] == why.NOTHING_SINCE  # what the Work queue page would say
    got = answer(server, "td-2")
    assert got["state"] == "none" and got["message"] == why.NOTHING_TASK
    assert [s["text"] for s in got["steps"]] == [why.STANDING["blocked"]] and MARKERS[5] not in json.dumps(got)


def test_the_route_only_reads_and_starts_nothing(server, monkeypatch):
    go_pro(monkeypatch)
    own = pointers.new_trace_id()
    write_tasks(server.home, [{"id": "td-41", "trace": own, "title": "T"}])
    trail(own)
    ef = effects.begin("gmail.archive", {"account": "me@example.com", "thread": "t1"},
                       {"kind": "tap", "ref": "/api/gmail", "at": "2026-11-02T10:00:10Z"}, trace=own, component="work-queue")
    effects.finish(ef, "done", True)
    feedback.record("done", "td-41", "result", "work-queue", trace=own)
    locks = []
    monkeypatch.setattr(mod, "_todo_lock", lambda: locks.append(1) or (_ for _ in ()).throw(AssertionError("no lock")))
    before = guard.state(server.home)
    assert before, "the stores exist"
    for td_id in ("td-41", "td-1", "x" * 70):
        assert ask(server, td_id)[0] == 200
    assert guard.state(server.home) == before, "no file changed or was made"
    assert server.calls == [] and locks == [], "no page was rebuilt, no process started, no lock taken"


@pytest.mark.parametrize("break_it", ["telemetry", "effects", "feedback"])
def test_a_store_that_cannot_be_read_answers_unreadable_and_the_server_keeps_answering(server, monkeypatch, break_it):
    go_pro(monkeypatch)
    own = pointers.new_trace_id()
    write_tasks(server.home, [{"id": "td-41", "trace": own}])
    trail(own)
    ef = effects.begin("gmail.archive", {"account": "me@example.com", "thread": "t1"},
                       {"kind": "tap", "ref": "/api/gmail", "at": "2026-11-02T10:00:10Z"}, trace=own, component="work-queue")
    effects.finish(ef, "done", True)
    feedback.record("done", "td-41", "result", "work-queue", trace=own)
    path = {"telemetry": Path(telemetry._path(telemetry._DB)), "effects": effects.ledger_path(),
            "feedback": feedback.feedback_path()}[break_it]
    assert path.exists(), (break_it, path)
    if break_it == "telemetry":
        path.write_bytes(b"\x00not a store\xff" * 50)
    else:
        path.chmod(0)  # a file there that can't be opened: the ledger and the feedback file skip a damaged line, not this
    got = answer(server, "td-41")
    assert got["state"] == "unreadable" and got["message"] == why.UNREADABLE and got["footer"] == why.PARTIAL_FOOTER
    assert got["steps"][-1]["kind"] == "now", "the task's own file was read, so where it stands is still said"
    assert send(server, "GET", "/healthz")[:2] == (200, "ok")
    assert answer(server, "td-1") == why.empty("none", True)


def test_a_task_file_that_cannot_be_read_answers_unreadable_logs_the_error_and_the_server_keeps_answering(server, monkeypatch, capsys):
    go_pro(monkeypatch)
    (server.home / "todo.json").write_text("{not json")
    assert answer(server, "td-41") == why.empty("unreadable")
    assert "JSONDecodeError" in capsys.readouterr().err
    assert send(server, "GET", "/healthz")[:2] == (200, "ok")


def test_when_the_why_module_itself_cannot_load_the_answer_is_still_unreadable_and_not_an_error_page(server, monkeypatch):
    go_pro(monkeypatch)
    write_tasks(server.home, [{"id": "td-41"}])
    monkeypatch.setitem(sys.modules, "assistant.why", None)
    monkeypatch.delattr(sys.modules["assistant"], "why", raising=False)
    got = answer(server, "td-41")
    assert got["state"] == "unreadable" and got["steps"] == [] and set(got) == set(why.empty("none"))


def test_the_request_guard_applies_exactly_as_for_another_route(server, monkeypatch):
    go_pro(monkeypatch)
    write_tasks(server.home, [{"id": "td-1"}])
    for path in ("/why/td-1", "/dispatch-now/td-1"):
        refused = [send(server, "POST", path, headers)[:2] for headers in
                   ([], [("Origin", "https://evil.example")], [("Origin", "null")],
                    [("Origin", "null"), ("X-Assistant-Token", "wrong")],
                    [("Origin", "https://evil.example"), ("X-Assistant-Token", token())])]
        assert [status for status, _ in refused] == [403] * 5, path
    assert send(server, "POST", "/why/td-1", [("Origin", "https://evil.example")])[1] == send(
        server, "POST", "/dispatch-now/td-1", [("Origin", "https://evil.example")])[1]
    assert send(server, "POST", "/why/td-1", [("Origin", server.origin)])[0] == 200  # the page's own origin, no token
    assert send(server, "POST", "/why/td-1", [("Origin", "null"), ("X-Assistant-Token", token())])[0] == 200
    assert send(server, "POST", "/why/td-1", [("X-Assistant-Token", token())], host=["evil.example"])[0] == 403
    assert send(server, "GET", "/why/td-1", HEADERS())[0] == 404, "only POST"


def test_in_the_default_mode_the_route_answers_exactly_as_an_unknown_path_does(server, monkeypatch):
    go_default(monkeypatch)
    write_tasks(server.home, [{"id": "td-1"}])
    unknown = send(server, "POST", "/no-such-route", HEADERS())
    assert unknown[:2] == (404, "not found")  # the answer at origin/main, recorded in test_dashboard_request_guard

    def shape(found):
        status, text, response = found
        return status, text, sorted((k, v) for k, v in response.getheaders() if k not in ("Date", "Server"))

    for path in ("/why/td-1", "/why/td-999", "/why/x", "/why/td-1/extra"):
        assert shape(send(server, "POST", path, HEADERS())) == shape(unknown), path
    assert send(server, "POST", "/why", HEADERS())[:2] == (404, "not found")


def test_the_answer_holds_no_content_of_the_task_or_of_what_was_said_about_it(server, monkeypatch):
    go_pro(monkeypatch)
    own = pointers.new_trace_id()
    hostile = {"id": "td-41", "trace": own, "title": MARKERS[0], "detail": MARKERS[1] + "\n\nRESULT: " + MARKERS[4],
               "source": MARKERS[2] + " " + TOKEN_SHAPES[0], "url": "https://example.com/" + MARKERS[3],
               "statusReason": MARKERS[5] + TOKEN_SHAPES[2], "result": " ".join(TOKEN_SHAPES), "status": "done",
               "dispatchedWs": TOKEN_SHAPES[4]}
    write_tasks(server.home, [hostile])
    trail(own)
    feedback.record("tell", "td-41", "result", "work-queue", trace=own, words=" ".join([MARKERS[6], *TOKEN_SHAPES]))
    status, text, _ = ask(server, "td-41")
    assert status == 200 and json.loads(text)["state"] == "ok"
    for needle in [*MARKERS, *TOKEN_SHAPES]:
        assert needle not in text, needle


def test_it_is_fast_with_large_stores_and_reads_a_bounded_amount_of_each(server, monkeypatch):
    go_pro(monkeypatch)
    own, other = pointers.new_trace_id(), pointers.new_trace_id()
    write_tasks(server.home, [{"id": f"td-{n}", "trace": other} for n in range(300)] + [{"id": "td-41", "trace": own}])
    trail(own)
    telemetry.emit_many([("task", {"trace": other, "subject": "td-1", "component": "pulse", "state": "in-progress",
                                   "prev_state": "open"}) for _ in range(5000)])
    telemetry.emit_many([("task", {"trace": own, "subject": "td-41", "component": "pulse", "state": "in-progress",
                                   "prev_state": "open"}) for _ in range(2000)])  # a long trail of its own
    began = time.monotonic()
    got = answer(server, "td-41")
    took = time.monotonic() - began
    assert got["state"] == "ok" and len(got["steps"]) <= why.SHOWN
    assert took < 20, took  # the expected time is a fraction of a second; this catches only an unbounded read
    print("route took", round(took, 3), "seconds")


# ─── the card and the page ─────────────────────────────────────────────────────────────────────────────────────

def render_page(tmp_path, monkeypatch, pro, items=None, constants=None):
    """The dashboard file the renderer writes, for a fixed moment and token, so two renders can be compared."""
    import datetime
    import importlib.util
    from pathlib import Path as P
    home = tmp_path / ("pro" if pro else "default")
    (home / ".claude/cache").mkdir(parents=True)
    (home / ".assistant").mkdir()
    (home / ".claude/cache/world.json").write_text(json.dumps({"counts": {}, "live_sessions": [], "workspaces": [], "todo": {}}))
    (home / ".claude/assistant-todo.json").write_text(json.dumps({"items": items if items is not None else [
        {"id": "td-1", "title": "First", "priority": "P1", "status": "open", "autoDispatch": False},
        {"title": "No id", "priority": "P2", "status": "blocked", "statusReason": "r"}],
        "completed": [{"id": "td-9", "title": "Done", "closedAt": "2026-11-02T00:00:00Z"}]}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(mode, "current", lambda: "pro" if pro else "default")
    spec = importlib.util.spec_from_file_location("renderer_why_" + home.name,
                                                  P(__file__).resolve().parent.parent / "bin/render-assistant-page.py")
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    fixed = datetime.datetime(2026, 11, 28, 12, 0, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr(renderer, "utc_now", lambda: fixed)
    monkeypatch.setattr(renderer, "page_token", lambda: "TOKEN")
    for name, value in (constants or {}).items():
        monkeypatch.setattr(renderer, name, value)
    renderer.render()
    return (home / ".claude/assistant-dashboard.html").read_text()


def test_pro_mode_shows_why_on_a_card_with_an_id_and_not_on_one_without(tmp_path, monkeypatch):
    page = render_page(tmp_path, monkeypatch, pro=True)
    assert page.count('class="tool-btn td-why"') == 1
    assert '<button class="tool-btn td-why" data-id="td-1" aria-expanded="false"' in page
    assert page.count('<details class="todo-why"') == 1 and 'data-context-key="why-td-1"' in page
    card = page[page.index('data-task-id="td-1"'):page.index("Recently completed")]
    assert card.index("td-context-toggle") < card.index("td-why") < card.index("td-remove"), "beside the others"
    assert card.index("td-remove") < card.index("<details"), "the panel is under the buttons"
    assert "Recently completed" in page and 'data-id="td-9"' not in page, "completed rows get nothing"
    inside = page[page.index('<main id="dashboard-content"'):]
    assert "function whyLoad" in inside and ".todo-why" in inside.split("</style>")[0], "they travel with the content"
    head = page[:page.index('<main id="dashboard-content"')]
    assert "whyLoad" not in head and "todo-why" not in head, "and are not in the head, which a refresh doesn't swap"


def test_the_default_page_has_no_part_of_the_feature_whatever_the_feature_is_made_of(tmp_path, monkeypatch):
    """Every part (button, panel, style, script) is swapped for a marker: the default page must be the same page."""
    plain = render_page(tmp_path / "a", monkeypatch, pro=False)
    marked = render_page(tmp_path / "b", monkeypatch, pro=False, constants={
        "WHY_PANEL": "PANEL{id}", "WHY_CSS": "CSSMARK", "WHY_JS": "JSMARK"})
    assert plain == marked.replace("/b/", "/a/")
    for word in ("td-why", "todo-why", "whyLoad", "why-body", "Why?", "/why/"):
        assert word not in plain, word
    pro_marked = render_page(tmp_path / "c", monkeypatch, pro=True, constants={
        "WHY_PANEL": "PANEL{id}", "WHY_CSS": "CSSMARK", "WHY_JS": "JSMARK"})
    assert "PANELtd-1" in pro_marked and "CSSMARK" in pro_marked and "JSMARK" in pro_marked
    assert pro_marked.count("CSSMARK") == 1 and pro_marked.count("JSMARK") == 1


def test_the_card_of_the_default_page_is_what_it_always_was(tmp_path, monkeypatch):
    page = render_page(tmp_path, monkeypatch, pro=False)
    start = page.index('<div class="row todo-row" data-task-id="td-1"')
    card = page[start:page.index("</div>\n</div>", start)]
    assert card.count("<button") == 7 and "td-dispatch" in card and "td-context-toggle" in card and "td-remove" in card
    assert "Why" not in card


def test_the_head_of_the_page_is_the_same_in_both_modes_so_a_switch_without_a_reload_has_nothing_to_miss(tmp_path, monkeypatch):
    default = render_page(tmp_path / "a", monkeypatch, pro=False)
    pro = render_page(tmp_path / "b", monkeypatch, pro=True)
    cut = '<main id="dashboard-content"'
    assert default[:default.index(cut)].replace("/a/", "/b/") == pro[:pro.index(cut)]
    # What the feature needs sits in the Tasks tab's own content, once, ahead of the cards.
    todos = pro[pro.index('data-panel="todos"'):]
    assert todos.count("<style>\n.row.todo-row .todo-why") == 1 and todos.count('id="why-source"') == 1
    assert todos.index('id="why-source"') < todos.index('class="tool-btn td-why"')
    assert 'type="text/plain"' in todos[todos.index('id="why-source"') - 40:todos.index('id="why-source"')], "inert"
    assert "td-why" in todos and 'onclick="if(!window.whyToggle)' in todos


def test_a_pro_tasks_tab_with_no_task_card_carries_none_of_the_feature(tmp_path, monkeypatch):
    page = render_page(tmp_path, monkeypatch, pro=True, items=[{"title": "No id", "priority": "P2", "status": "open"}])
    assert "why-source" not in page and "todo-why" not in page and "td-why" not in page
