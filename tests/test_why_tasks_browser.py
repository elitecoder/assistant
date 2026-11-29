"""The "Why?" button on a task card (Pro mode), in a real browser, against the real dashboard server handler.

The page is served over http by the server and opened as a local file; Chromium clicks the button and reads the steps.
The page's own 15-second refresh is run by calling its function, since the page's clock is the real one here.

The last test runs the whole journey under the browser's coverage profiler and requires every line and block of the
script this feature adds (`WHY_JS` in bin/render-assistant-page.py) to have run: that script is its own element in the
Pro page, so the dashboard drive's coverage report (which measures the shared script) doesn't see it.

Skipped when Playwright or its Chromium isn't installed.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from assistant import mode, telemetry, todostore  # noqa: E402
from test_dashboard_guard_browser import (  # noqa: E402,F401 - the real server, page and browser fixtures
    browser, dashboard, never_the_real_port, server_mod, watch)

WHEN = re.compile(r"^(Today|[A-Z][a-z]{2} \d{1,2},) \d{1,2}:\d{2}")
SENT = "You sent a Work queue row to an agent for a first pass. It became this task."
NOW_LINE = "Waiting for you. Start automatically is off, so Assistant starts it only when you select Queue to start."
STARTED = "Assistant started an agent on it."
DONE = "The agent reported it finished."


def trace_of(dashboard, td_id="td-1"):
    items = json.loads(dashboard.todo.read_text())["items"]
    return todostore.trace_of(next(i for i in items if i["id"] == td_id))


def trail(dashboard):
    """Records for td-1 (sent, failed to start, started, started again on the pulse's next round, reported done)."""
    trace = trace_of(dashboard)
    telemetry.emit("task", trace, "td-1", "work-queue", state="open", origin="work-queue", mode="assist")
    for _ in range(3):  # the same thing three times in a row is one step, with a count and the last time
        telemetry.emit("dispatch", trace, "td-1", "pulse", outcome="failed", ok=False, reason="session_tool_down")
    telemetry.emit("dispatch", trace, "td-1", "pulse", outcome="done", ok=True, workspace="workspace:1000010013",
                   confirmed=True)
    telemetry.emit("task", trace, "td-1", "cli", state="done", prev_state="in-progress")


def open_page(browser, dashboard, how="http", width=1280, height=900):
    page = browser.new_page(viewport={"width": width, "height": height})
    never_the_real_port(page.context)
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(f"http://127.0.0.1:{dashboard.port}/#todos" if how == "http" else dashboard.local.as_uri() + "#todos")
    page.locator('[data-tab="todos"]').click()
    return page


def panel(page, td_id="td-1"):
    return page.locator(f'.todo-why[data-id="{td_id}"]')


def button(page, td_id="td-1"):
    return page.locator(f'.td-why[data-id="{td_id}"]')


def lines_of(page, td_id="td-1"):
    return page.locator(f'.todo-why[data-id="{td_id}"] .why-steps li').all_inner_texts()


def wait_filled(page, td_id="td-1"):
    page.wait_for_function(
        "id => !!document.querySelector(`.todo-why[data-id=\"${id}\"] .why-foot`)", arg=td_id)


def test_selecting_why_opens_the_steps_oldest_first_and_selecting_it_again_closes_them(browser, dashboard):
    trail(dashboard)
    page = open_page(browser, dashboard)
    assert not panel(page).is_visible() and button(page).get_attribute("aria-expanded") == "false"
    assert button(page, "td-2").is_visible(), "every card with an id has one"
    button(page).click()
    wait_filled(page)
    assert panel(page).is_visible() and button(page).get_attribute("aria-expanded") == "true"
    rows = lines_of(page)
    assert len(rows) == 5
    assert SENT in rows[0] and STARTED in rows[2] and DONE in rows[3]
    assert "Assistant tried to start an agent 3 times and couldn't: cmux didn't answer." in rows[1]
    assert "Last time:" in rows[1] and "Last time:" not in rows[0]
    assert all(WHEN.match(row) for row in rows[:4]), rows
    assert rows[4].startswith("Now") and NOW_LINE in rows[4] and not WHEN.match(rows[4])
    assert page.locator('.todo-why[data-id="td-1"] .why-steps li').last.get_attribute("data-kind") == "now"
    foot = page.locator('.todo-why[data-id="td-1"] .why-foot').inner_text()
    assert foot == "This is everything Assistant has recorded about this item. The record stays on this Mac."
    assert panel(page, "td-2").is_hidden()
    button(page).click()
    page.wait_for_function("!document.querySelector('.todo-why[data-id=\"td-1\"]').open")
    page.wait_for_function("document.querySelector('.td-why[data-id=\"td-1\"]').getAttribute('aria-expanded') === 'false'")
    assert not panel(page).is_visible()
    button(page).click()  # and again: it opens again, shown at once from what it already knew
    wait_filled(page)
    assert len(lines_of(page)) == 5
    assert not page.errors, page.errors
    page.close()


def test_a_task_with_nothing_recorded_says_so_and_an_unreadable_store_says_that(browser, dashboard):
    page = open_page(browser, dashboard)
    button(page, "td-2").click()
    wait_filled(page, "td-2")
    body = panel(page, "td-2").inner_text()
    assert "Assistant has nothing recorded about this task yet." in body and "starts one at the next refresh" not in body
    assert len(lines_of(page, "td-2")) == 1 and lines_of(page, "td-2")[0].startswith("Now"), "where it stands, always"
    assert "This is everything Assistant has recorded" in body
    trail(dashboard)
    Path(telemetry._path(telemetry._DB)).write_bytes(b"\x00damaged\xff" * 80)
    button(page).click()
    wait_filled(page)
    body = panel(page).inner_text()
    assert "Assistant can't read its record right now. Nothing is lost; try again in a minute." in body
    assert "Some of it couldn't be read" in body
    page.close()


def test_the_remaining_states_of_an_answer_are_shown_the_way_the_work_queue_page_shows_them(browser, dashboard, monkeypatch):
    many = {"state": "ok", "more": 7, "message": "", "left_out": "7 earlier steps aren't shown here.",
            "note": "A note.", "footer": "The footer.",
            "steps": [{"at": 1_700_000_000.0, "kind": "task", "text": "One thing happened."},
                      {"at": 1_700_000_100.0, "kind": "started", "text": "It happened again. This happened 2 times.",
                       "count": 2, "last": 1_700_000_200.0}]}
    monkeypatch.setattr(server_mod, "why_of_task", lambda td_id: many)
    page = open_page(browser, dashboard)
    button(page).click()
    wait_filled(page)
    rows = lines_of(page)
    assert "One thing happened." in rows[0] and "Last time:" not in rows[0]
    assert "This happened 2 times. Last time:" in rows[1]
    text = panel(page).inner_text()
    assert "7 earlier steps aren't shown here." in text and "A note." in text and "The footer." in text
    page.close()


def test_the_panel_is_neither_closed_nor_emptied_by_the_pages_own_refresh(browser, dashboard):
    trail(dashboard)
    page = open_page(browser, dashboard)
    button(page).click()
    wait_filled(page)
    marker = "document.querySelector('.todo-why[data-id=\"td-1\"]').dataset.mark = 'same element'"
    page.evaluate(marker)
    assert page.evaluate("refreshDashboard()") is False, "the refresh waits while a panel is open"
    assert panel(page).get_attribute("data-mark") == "same element" and panel(page).is_visible()
    assert len(lines_of(page)) == 5
    # A refresh that does swap the page (the mode switch asks for one): the panel comes back open, with its steps at once.
    held = []
    page.route("**/why/td-1", lambda route: held.append(route))
    assert page.evaluate("refreshDashboard(true, true)") is True
    assert panel(page).get_attribute("data-mark") is None, "the page really was swapped"
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-1\"]').open")
    page.wait_for_function("document.querySelectorAll('.todo-why[data-id=\"td-1\"] .why-steps li').length === 5")
    assert held, "and it asked again meanwhile"
    assert button(page).get_attribute("aria-expanded") == "true"
    for route in held:
        route.continue_()
    page.unroute("**/why/td-1")
    wait_filled(page)
    assert len(lines_of(page)) == 5 and panel(page).is_visible()
    assert not page.errors, page.errors
    page.close()


def test_an_answer_that_arrives_after_the_panel_was_closed_or_the_card_removed_does_nothing(browser, dashboard):
    trail(dashboard)
    page = open_page(browser, dashboard)
    held = []
    page.route("**/why/*", lambda route: held.append(route))
    button(page).click()
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-1\"] .why-body').textContent === 'Loading'")
    button(page).click()  # closed before the answer came
    page.wait_for_function("!document.querySelector('.todo-why[data-id=\"td-1\"]').open")
    held.pop().continue_()
    page.wait_for_timeout(300)
    assert panel(page).evaluate("el => el.querySelector('.why-body').textContent") == "Loading"
    button(page).click()
    page.wait_for_function("document.querySelectorAll('.todo-why[data-id=\"td-1\"]').length === 1 && "
                           "document.querySelector('.todo-why[data-id=\"td-1\"]').open && " + str(len(held)) + " >= 0")
    page.wait_for_timeout(200)
    page.evaluate("document.querySelector('.todo-why[data-id=\"td-1\"]').remove()")  # the card is gone when it arrives
    for route in held:
        route.continue_()
    page.wait_for_timeout(300)
    assert not page.errors, page.errors
    page.close()


def test_a_request_that_fails_says_so_and_keeps_what_was_already_shown(browser, dashboard):
    trail(dashboard)
    page = open_page(browser, dashboard)
    page.route("**/why/*", lambda route: route.abort())
    button(page).click()
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-1\"] .why-body').textContent.includes('couldn')")
    assert "Assistant couldn’t load this. Close it and try again." in panel(page).inner_text()
    page.unroute("**/why/*")
    button(page).click()  # close
    button(page).click()  # open: the server answers now
    wait_filled(page)
    assert len(lines_of(page)) == 5
    page.route("**/why/*", lambda route: route.fulfill(status=403, body="Refused"))
    button(page).click()
    button(page).click()  # opened again with the answer it has, while the server now refuses
    page.wait_for_timeout(400)
    assert len(lines_of(page)) == 5, "what it had stays when the next ask fails"
    page.close()


def test_it_works_from_the_keyboard_alone(browser, dashboard):
    trail(dashboard)
    page = open_page(browser, dashboard)
    button(page).focus()
    page.keyboard.press("Enter")
    wait_filled(page)
    assert panel(page).is_visible() and button(page).get_attribute("aria-expanded") == "true"
    assert page.evaluate("document.activeElement.matches('.td-why')"), "focus stays on the button"
    page.keyboard.press("Space")
    page.wait_for_function("document.querySelector('.td-why[data-id=\"td-1\"]').getAttribute('aria-expanded') === 'false'")
    page.close()


def test_a_page_opened_as_a_local_file_still_asks_the_server_and_sends_the_token(browser, dashboard):
    trail(dashboard)
    page = browser.new_page()
    never_the_real_port(page.context)
    seen = watch(page)
    page.goto(dashboard.local.as_uri() + "#todos")
    page.locator('[data-tab="todos"]').click()
    button(page).click()
    wait_filled(page)
    assert len(lines_of(page)) == 5
    from assistant import apitoken
    assert seen == [("POST", "why/td-1", 200, apitoken.ensure())], seen
    page.close()


def test_on_a_phone_the_panel_fits_the_window_and_the_times_sit_above_their_sentences(browser, dashboard):
    trail(dashboard)
    page = open_page(browser, dashboard, width=375, height=800)
    button(page).click()
    wait_filled(page)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    box = panel(page).bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 375
    first = page.locator('.todo-why[data-id="td-1"] .why-steps li').first
    time_box, li_box = first.locator("time").bounding_box(), first.bounding_box()
    assert time_box["width"] > 0 and li_box["height"] > time_box["height"] * 1.5, "stacked, not side by side"
    page.close()


def set_open(page, want, td_id="td-1"):
    """Click the button only if the panel is not already as wanted, and wait for the button to say so."""
    state = "true" if want else "false"
    if button(page, td_id).get_attribute("aria-expanded") != state:
        button(page, td_id).click()
    page.wait_for_function("([id, state]) => document.querySelector(`.td-why[data-id=\"${id}\"]`)"
                           ".getAttribute('aria-expanded') === state", arg=[td_id, state])


def uncovered(entries, source, start):
    """The lines, from `start` on, of the script `source` where code never ran, by the profiler's block ranges."""
    count = [None] * len(source)
    ranges = sorted((r for entry in entries for f in entry["functions"] for r in f["ranges"]),
                    key=lambda r: (r["startOffset"], -r["endOffset"]))
    for r in ranges:  # outer ranges first, so an inner block overrides the function around it
        for at in range(r["startOffset"], min(r["endOffset"], len(source))):
            count[at] = r["count"]
    seen = {}
    for at in range(start, len(source)):
        if count[at] == 0 and not source[at].isspace():
            seen.setdefault(source.count("\n", 0, at) + 1, source.splitlines()[source.count("\n", 0, at)].strip())
    return seen


def test_every_line_and_block_of_the_script_this_adds_runs_in_the_scenarios_above(browser, dashboard, monkeypatch):
    """Runs the scenarios again on one page, with the profiler on, and fails on any line or block of `WHY_JS`
    that never ran. (The dashboard drive's report measures the shared script only.)"""
    renderer_source = (Path(__file__).resolve().parent.parent / "bin/render-assistant-page.py").read_text()
    why_js = re.search(r'WHY_JS = r"""(.*?)"""', renderer_source, re.S).group(1)
    trail(dashboard)
    page = open_page(browser, dashboard)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Profiler.enable")
    cdp.send("Debugger.enable")
    cdp.send("Profiler.startPreciseCoverage", {"callCount": True, "detailed": True})
    page.reload()
    page.locator('[data-tab="todos"]').click()
    # Open, close, open: the first load, and a load with an answer already known.
    button(page).click()
    wait_filled(page)
    button(page).click()
    page.wait_for_function("!document.querySelector('.todo-why[data-id=\"td-1\"]').open")
    button(page).click()
    wait_filled(page)
    # Another task's panel, and a swap of the page with a panel open, and a toggle of another kind of details.
    page.evaluate("refreshDashboard(true, true)")
    page.wait_for_function("document.querySelectorAll('.todo-why[data-id=\"td-1\"] .why-steps li').length === 5")
    page.evaluate("document.body.insertAdjacentHTML('beforeend', '<details id=\"other\"><summary>x</summary>y</details>');"
                  "document.getElementById('other').open = true")
    page.wait_for_timeout(100)
    # An answer that arrives after its panel was closed, then one that arrives after its card is gone.
    held = []
    page.route("**/why/*", lambda route: held.append(route))
    set_open(page, False)
    set_open(page, True)  # the ask is held
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-1\"] .why-body').textContent !== ''")
    set_open(page, False)  # closed before the answer
    held.pop(0).continue_()
    page.wait_for_timeout(200)
    set_open(page, True, "td-2")
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-2\"]').open && "
                           "document.querySelector('.todo-why[data-id=\"td-2\"] .why-body').textContent === 'Loading'")
    page.evaluate("document.querySelector('.todo-why[data-id=\"td-2\"]').remove()")
    for route in held:
        route.continue_()
    page.unroute("**/why/*")
    page.wait_for_timeout(200)
    # A refused ask and a failed one while an answer is known, then a failed one with none known.
    set_open(page, False)
    page.route("**/why/*", lambda route: route.fulfill(status=403, body="Refused"))
    set_open(page, True)
    page.wait_for_timeout(300)
    assert page.evaluate("whyStates['td-1'].steps.length") == 5
    set_open(page, False)
    page.evaluate("delete whyStates['td-1']")
    page.unroute("**/why/*")
    page.route("**/why/*", lambda route: route.abort())
    set_open(page, True)
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-1\"] .why-body').textContent.includes('couldn')")
    page.unroute("**/why/*")
    # A task with no steps and an answer with every field filled.
    monkeypatch.setattr(server_mod, "why_of_task", lambda td_id: {
        "state": "ok", "more": 2, "message": "A message.", "left_out": "Two earlier steps aren't shown here.",
        "note": "A note.", "footer": "A footer.",
        "steps": [{"at": 1_700_000_000.0, "kind": "x", "text": "Once."},
                  {"at": 1_700_000_100.0, "kind": "x", "text": "Twice.", "count": 2, "last": 1_700_000_200.0}]})
    set_open(page, False)
    page.evaluate("delete whyStates['td-1']")
    set_open(page, True)
    page.wait_for_function("document.querySelector('.todo-why[data-id=\"td-1\"] .why-body').textContent.includes('A footer.')")
    entries = []
    for entry in cdp.send("Profiler.takePreciseCoverage")["result"]:
        source = cdp.send("Debugger.getScriptSource", {"scriptId": entry["scriptId"]})["scriptSource"]
        if "function whyFill" in source:
            entries.append((entry, source))
    assert entries, "the page's scripts were not captured"
    source = entries[0][1]
    start = source.index(why_js.strip().splitlines()[0])
    missing = uncovered([e for e, _ in entries], source, start)
    assert missing == {}, missing
    assert not page.errors, page.errors
    page.close()


def switch_mode(dashboard, monkeypatch, pro):
    """Save the mode and rebuild the page file, as the dashboard server does after the mode is changed."""
    monkeypatch.setattr(mode, "current", lambda: "pro" if pro else "default")
    sys.modules["renderer_guard_browser"].render()
    page = dashboard.home / ".claude/assistant-dashboard.html"
    dashboard.local.write_text(page.read_text().replace("127.0.0.1:9876", f"127.0.0.1:{dashboard.port}"))


def opened_in_default_then_switched(browser, dashboard, monkeypatch):
    """The reviewers' sequence: load in default mode, save Pro, and swap the content as "Turn Pro mode on" does."""
    trail(dashboard)
    switch_mode(dashboard, monkeypatch, pro=False)
    page = open_page(browser, dashboard)
    assert page.locator(".td-why").count() == 0 and page.locator("#why-source").count() == 0
    switch_mode(dashboard, monkeypatch, pro=True)
    assert page.evaluate("refreshDashboard(true, true)") is True
    return page


def nothing_stray_before_the_click(page):
    assert page.locator(".td-why").count() == 2, "the Pro cards arrived"
    assert page.evaluate("typeof whyToggle") == "undefined", "the script has not been needed yet"
    assert page.locator(".todo-why").count() == 2 and page.locator(".todo-why:visible").count() == 0
    assert page.locator(".todo-why summary:visible").count() == 0 and page.locator("#why-source:visible").count() == 0
    assert page.evaluate("document.querySelector('.tab-panel.active details[open]')") is None
    assert page.evaluate("[...document.querySelectorAll('.todo-why')].every(d => getComputedStyle(d).display === 'none' "
                         "&& getComputedStyle(d.querySelector('summary')).display === 'none')"), "no box, no marker row"
    text = page.locator('.row.todo-row[data-task-id="td-1"]').inner_text()
    assert "Why?" in text and text.count("Why?") == 1, "only the button says it"
    assert "▸" not in text and "\u25b8" not in text and "function" not in text, text
    assert page.evaluate("refreshDashboard()") is True, "the page's own refresh is not paused"


def test_a_page_loaded_in_default_mode_and_switched_to_pro_shows_nothing_stray_and_one_click_opens_the_panel(browser, dashboard, monkeypatch):
    page = opened_in_default_then_switched(browser, dashboard, monkeypatch)
    nothing_stray_before_the_click(page)
    button(page).click()
    wait_filled(page)
    assert panel(page).is_visible() and button(page).get_attribute("aria-expanded") == "true"
    assert len(lines_of(page)) == 5 and SENT in lines_of(page)[0]
    assert page.evaluate("refreshDashboard()") is False, "now that a panel is open the refresh waits, as it always did"
    button(page).click()
    page.wait_for_function("!document.querySelector('.todo-why[data-id=\"td-1\"]').open")
    assert not page.errors, page.errors
    page.close()


def test_the_same_by_keyboard_one_enter_opens_the_panel(browser, dashboard, monkeypatch):
    page = opened_in_default_then_switched(browser, dashboard, monkeypatch)
    nothing_stray_before_the_click(page)
    button(page).focus()
    page.keyboard.press("Enter")
    wait_filled(page)
    assert panel(page).is_visible() and len(lines_of(page)) == 5
    assert page.evaluate("document.activeElement.matches('.td-why')")
    assert not page.errors, page.errors
    page.close()


def test_a_page_loaded_in_default_mode_and_switched_after_a_reload_of_its_content_by_the_refresh_works_too(browser, dashboard, monkeypatch):
    """The mode changed from the command line or another tab: the page's own 15-second refresh brings the new cards."""
    trail(dashboard)
    switch_mode(dashboard, monkeypatch, pro=False)
    page = open_page(browser, dashboard)
    switch_mode(dashboard, monkeypatch, pro=True)
    page.evaluate("refreshDashboard(true, true)")
    button(page, "td-2").click()
    wait_filled(page, "td-2")
    assert panel(page, "td-2").is_visible() and not panel(page).is_visible()
    page.close()


def test_switching_back_to_default_while_a_page_is_open_leaves_no_button_and_no_error(browser, dashboard, monkeypatch):
    trail(dashboard)
    page = open_page(browser, dashboard)
    button(page).click()
    wait_filled(page)
    switch_mode(dashboard, monkeypatch, pro=False)
    assert page.evaluate("refreshDashboard(true, true)") is True
    assert page.locator(".td-why").count() == 0 and page.locator(".todo-why").count() == 0
    assert page.locator("#why-source").count() == 0
    assert not page.errors, page.errors
    page.close()
