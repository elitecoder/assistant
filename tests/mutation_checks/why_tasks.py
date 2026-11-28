"""Checks on "Why?" for a task on the Tasks tab (Pro mode): the route in bin/todo-server.py and the card, the panel and
the script in bin/render-assistant-page.py."""

ROUTE = "tests/test_why_tasks.py::"
BROWSER = "tests/test_why_tasks_browser.py::"
DEFAULT_ROUTE = ROUTE + "test_in_the_default_mode_the_route_answers_exactly_as_an_unknown_path_does"
DEFAULT_PAGE = ROUTE + "test_the_default_page_has_no_part_of_the_feature_whatever_the_feature_is_made_of"
NONE_SAME = ROUTE + "test_unknown_malformed_and_nothing_recorded_ids_all_get_the_same_none_answer"
OPENS = BROWSER + "test_selecting_why_opens_the_steps_oldest_first_and_selecting_it_again_closes_them"
SERVER = "bin/todo-server.py"
RENDERER = "bin/render-assistant-page.py"
ANSWER_NONE = '        return why.empty("none") if answer["state"] == "none" else answer  # one "none", whatever the reason\n'

CHECKS = (
    (
        "the route exists in Pro mode only: in the default mode it is an unknown path",
        SERVER,
        '        if len(parts) == 2 and parts[0] == "why" and _pro():\n',
        '        if len(parts) == 2 and parts[0] == "why":\n',
        DEFAULT_ROUTE,
    ),
    (
        "the button is on the card in Pro mode only",
        RENDERER,
        """Why?</button>') if pro else \"\"""",
        """Why?</button>') if True else \"\"""",
        DEFAULT_PAGE,
    ),
    (
        "the panel is on the card in Pro mode only",
        RENDERER,
        '+ (WHY_PANEL.format(id=e(td_id)) if pro else "")',
        '+ (WHY_PANEL.format(id=e(td_id)) if True else "")',
        DEFAULT_PAGE,
    ),
    (
        "the script and the styles are on the page in Pro mode only, so the default page is the page it always was",
        RENDERER,
        "    if pro:  # the default page carries no part of this\n",
        "    if True:  # the default page carries no part of this\n",
        DEFAULT_PAGE,
    ),
    (
        "the request guard applies to the new route as to every other",
        SERVER,
        "        # Before any routing: every POST, reads included, passes the one guard.\n        if self._post_refused():\n",
        "        # Before any routing: every POST, reads included, passes the one guard.\n"
        "        if not self.path.startswith(\"/why/\") and self._post_refused():\n",
        ROUTE + "test_the_request_guard_applies_exactly_as_for_another_route",
    ),
    (
        "an id the task file doesn't hold gets the same answer as one nothing is recorded for",
        SERVER,
        '        if found is None:\n            return why.empty("none")\n',
        '        if found is None:\n            return why.empty("unreadable")\n',
        NONE_SAME,
    ),
    (
        "a task nothing can be said about gets the same answer as an unknown id, not why.read's own words",
        SERVER,
        ANSWER_NONE,
        "        return answer\n",
        ROUTE + "test_a_known_task_whose_records_say_nothing_in_a_sentence_is_the_same_none_answer",
    ),
    (
        "a malformed id is answered before anything is read",
        SERVER,
        '        if not TD_ID_RE.match(td_id):\n            return why.empty("none")\n',
        '        if False:\n            return why.empty("none")\n',
        ROUTE + "test_a_malformed_id_is_answered_before_anything_is_read",
    ),
    (
        "a task that was removed has no answer",
        SERVER,
        '*(data.get("completed") or [])]',
        '*(data.get("completed") or []), *(data.get("removed") or [])]',
        ROUTE + "test_a_task_in_completed_is_answered_and_one_in_removed_is_not_found",
    ),
    (
        "a task in completed is answered",
        SERVER,
        'for i in [*(data.get("items") or []), *(data.get("completed") or [])]',
        'for i in [*(data.get("items") or [])]',
        ROUTE + "test_a_task_in_completed_is_answered_and_one_in_removed_is_not_found",
    ),
    (
        "a task has no row that was first seen, so no note says it was already here before the record began",
        SERVER,
        "why.read(todostore.trace_of(found), row=False)",
        "why.read(todostore.trace_of(found), row=True)",
        ROUTE + "test_a_task_with_a_trace_of_its_own_answers_every_step_oldest_first_and_nothing_else",
    ),
    (
        "the route takes no lock a writer waits on",
        SERVER,
        "        data = json.loads(JSON_PATH.read_text())\n        found = next(",
        "        with _todo_lock():\n            data = json.loads(JSON_PATH.read_text())\n        found = next(",
        ROUTE + "test_the_route_only_reads_and_starts_nothing",
    ),
    (
        "the route starts no page rebuild",
        SERVER,
        "        answer = why.read(todostore.trace_of(found), row=False)\n",
        "        answer = why.read(todostore.trace_of(found), row=False)\n        rerender()\n",
        ROUTE + "test_the_route_only_reads_and_starts_nothing",
    ),
    (
        "a store or task file that can't be read answers in words, not with an error page",
        SERVER,
        "        traceback.print_exc()\n        return _why_unreadable()\n",
        "        raise\n",
        ROUTE + "test_a_task_file_that_cannot_be_read_answers_unreadable_logs_the_error_and_the_server_keeps_answering",
    ),
    (
        "the error is logged, not swallowed",
        SERVER,
        "        traceback.print_exc()\n        return _why_unreadable()\n",
        "        return _why_unreadable()\n",
        ROUTE + "test_a_task_file_that_cannot_be_read_answers_unreadable_logs_the_error_and_the_server_keeps_answering",
    ),
    (
        "an answer is still given when the why module itself can't load",
        SERVER,
        '        return {"state": "unreadable", "steps": [], "more": 0,',
        '        return {"state": "none", "steps": [], "more": 0,',
        ROUTE + "test_when_the_why_module_itself_cannot_load_the_answer_is_still_unreadable_and_not_an_error_page",
    ),
    (
        "the answer holds nothing of the task: no title, detail, source, link or result",
        SERVER,
        ANSWER_NONE,
        ANSWER_NONE.replace("else answer", "else {**answer, \"title\": found.get(\"title\")}"),
        ROUTE + "test_the_answer_holds_no_content_of_the_task_or_of_what_was_said_about_it",
    ),
    (
        "a panel that is open is left open by the page's own refresh (it reopens by its context key)",
        RENDERER,
        'data-context-key="why-{id}"',
        'data-why-key="why-{id}"',
        BROWSER + "test_the_panel_is_neither_closed_nor_emptied_by_the_pages_own_refresh",
    ),
    (
        "selecting the button again closes the panel",
        RENDERER,
        "  panel.open = !panel.open;\n",
        "  panel.open = true;\n",
        OPENS,
    ),
    (
        "a page opened as a local file asks the server at its own address",
        RENDERER,
        "assistantPost(serverUrl('/why/' + encodeURIComponent(id)), {})",
        "assistantPost('/why/' + encodeURIComponent(id), {})",
        BROWSER + "test_a_page_opened_as_a_local_file_still_asks_the_server_and_sends_the_token",
    ),
    (
        "a failed ask keeps the steps that were already shown",
        RENDERER,
        "    whyStates[id] = whyStates[id] || {failed: true};\n",
        "    whyStates[id] = {failed: true};\n",
        BROWSER + "test_a_request_that_fails_says_so_and_keeps_what_was_already_shown",
    ),
    (
        "an answer that arrives after the panel was closed is not painted",
        RENDERER,
        "  if (live && live.open) whyFill(live.querySelector('.why-body'), whyStates[id]);\n",
        "  if (live) whyFill(live.querySelector('.why-body'), whyStates[id]);\n",
        BROWSER + "test_an_answer_that_arrives_after_the_panel_was_closed_or_the_card_removed_does_nothing",
    ),
    (
        "each step is shown with its time",
        RENDERER,
        "      time.textContent = whyTime(step.at);\n",
        "      time.textContent = '';\n",
        OPENS,
    ),
)
