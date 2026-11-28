"""Checks on "Why?" for a task on the Tasks tab (Pro mode): the route in bin/todo-server.py and the card, the panel and
the script in bin/render-assistant-page.py."""

ROUTE = "tests/test_why_tasks.py::"
BROWSER = "tests/test_why_tasks_browser.py::"
DEFAULT_ROUTE = ROUTE + "test_in_the_default_mode_the_route_answers_exactly_as_an_unknown_path_does"
DEFAULT_PAGE = ROUTE + "test_the_default_page_has_no_part_of_the_feature_whatever_the_feature_is_made_of"
NONE_SAME = ROUTE + "test_unknown_and_malformed_ids_all_get_the_same_none_answer_in_a_task_s_words"
EXISTS = ROUTE + "test_a_task_that_exists_always_gets_its_now_line_even_when_nothing_else_is_recorded"
COMPLETED = ROUTE + "test_a_task_in_completed_is_answered_without_a_now_line_and_one_in_removed_is_not_found"
WHY = "src/assistant/why.py"
WHY_TEST = "tests/test_why.py::"
READ_TASK = "        return why.read(todostore.trace_of(found), row=False, task=found, current=bool(listed))\n"
OPENS = BROWSER + "test_selecting_why_opens_the_steps_oldest_first_and_selecting_it_again_closes_them"
SERVER = "bin/todo-server.py"
RENDERER = "bin/render-assistant-page.py"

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
        "the style and the script are in the Tasks tab in Pro mode only, so the default page is the page it always was",
        RENDERER,
        '                  if mode.is_pro() else "")\n',
        '                  if True else "")\n',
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
        "an id the task file doesn't hold gets the one none answer",
        SERVER,
        '        if found is None:\n            return why.empty("none", True)\n',
        '        if found is None:\n            return why.empty("unreadable")\n',
        NONE_SAME,
    ),
    (
        "a task that exists always gets its now line, even when nothing else is recorded about it",
        SERVER,
        READ_TASK,
        READ_TASK.replace("current=bool(listed)", "current=False"),
        EXISTS,
    ),
    (
        "a task that is already completed has no now line",
        SERVER,
        READ_TASK,
        READ_TASK.replace("current=bool(listed)", "current=True"),
        COMPLETED,
    ),
    (
        "a malformed id is answered before anything is read",
        SERVER,
        '        if not TD_ID_RE.match(td_id):\n            return why.empty("none", True)\n',
        '        if False:\n            return why.empty("none", True)\n',
        ROUTE + "test_a_malformed_id_is_answered_before_anything_is_read",
    ),
    (
        "a task that was removed has no answer",
        SERVER,
        'next((i for i in (data.get("completed") or [])',
        'next((i for i in (data.get("completed") or []) + (data.get("removed") or [])',
        COMPLETED,
    ),
    (
        "a task in completed is answered",
        SERVER,
        'next((i for i in (data.get("completed") or [])',
        'next((i for i in []',
        COMPLETED,
    ),
    (
        "a task has no row that was first seen, so no note says it was already here before the record began",
        SERVER,
        "why.read(todostore.trace_of(found), row=False, task=found",
        "why.read(todostore.trace_of(found), row=True, task=found",
        ROUTE + "test_a_task_with_a_trace_of_its_own_answers_every_step_oldest_first_and_nothing_else",
    ),
    (
        "the route takes no lock a writer waits on",
        SERVER,
        "        data = json.loads(JSON_PATH.read_text())\n        listed = [",
        "        with _todo_lock():\n            data = json.loads(JSON_PATH.read_text())\n        listed = [",
        ROUTE + "test_the_route_only_reads_and_starts_nothing",
    ),
    (
        "the route starts no page rebuild",
        SERVER,
        READ_TASK,
        "        rerender()\n" + READ_TASK,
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
        READ_TASK,
        "        return {**why.read(todostore.trace_of(found), row=False, task=found, current=bool(listed)), "
        "\"title\": found.get(\"title\")}\n",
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
        "each step is shown with its time, and the last one with the word Now",
        RENDERER,
        "      time.textContent = step.kind === 'now' ? 'Now' : whyTime(step.at);\n",
        "      time.textContent = '';\n",
        OPENS,
    ),
    (
        "the last step reads Now in the time column, not a time",
        RENDERER,
        "step.kind === 'now' ? 'Now' : whyTime(step.at)",
        "whyTime(step.at)",
        OPENS,
    ),
    (
        "a task's creation is said in the task's own voice",
        WHY,
        "        if for_task:\n            if origin == \"work-queue\":\n",
        "        if False:\n            if origin == \"work-queue\":\n",
        WHY_TEST + "test_a_task_says_how_it_was_made_in_its_own_voice_with_no_row_it_was_made_for",
    ),
    (
        "a row's creation sentences are the ones they always were",
        WHY,
        '"task": ("task", lambda r, typed, alone, for_task: _task(r, for_task)),',
        '"task": ("task", lambda r, typed, alone, for_task: _task(r, True)),',
        WHY_TEST + "test_the_creation_sentences_for_a_row_are_the_ones_they_always_were",
    ),
    (
        "Ask me and Off are told apart as the card and the dispatcher tell them apart",
        WHY,
        '"ask" if auto is None else "off" if auto is False else "auto"',
        '"off" if auto is None else "ask" if auto is False else "auto"',
        WHY_TEST + "test_where_a_task_stands_now_is_one_last_step_from_its_own_fields",
    ),
    (
        "the now line shows a workspace only when it is one",
        WHY,
        'workspace if isinstance(workspace, str) and WORKSPACE.fullmatch(workspace) else ""',
        'workspace if isinstance(workspace, str) else ""',
        WHY_TEST + "test_the_now_line_holds_fixed_words_and_a_workspace_id_and_nothing_a_task_says",
    ),
    (
        "a task that is no longer listed has no now line",
        WHY,
        "    last = standing(task, now) if current else None\n",
        "    last = standing(task, now)\n",
        WHY_TEST + "test_read_ends_with_the_now_line_only_for_a_task_that_is_still_listed_and_never_changes_a_row_s_answer",
    ),
    (
        "a task with nothing recorded does not say a record starts at the next refresh",
        WHY,
        "NOTHING_TASK if for_task else NONE_YET,",
        "NONE_YET,",
        WHY_TEST + "test_a_task_with_nothing_recorded_says_so_in_its_own_words_and_a_row_keeps_its_own",
    ),
    (
        "a task whose records say nothing in a sentence says it has nothing recorded in a task's words",
        WHY,
        "NOTHING_TASK if for_task else NOTHING_SINCE, cut)",
        "NOTHING_SINCE, cut)",
        WHY_TEST + "test_a_task_with_nothing_recorded_says_so_in_its_own_words_and_a_row_keeps_its_own",
    ),
    (
        "a parked task is not told to send a row it may not have",
        WHY,
        "(TASK_PARKED_HOW if for_task else",
        "(TASK_PARKED_HOW if False else",
        WHY_TEST + "test_a_parked_start_tells_a_task_how_to_run_it_again_without_a_row_it_may_not_have",
    ),
    (
        "the style and the script are not in the page's head, which a refresh doesn't swap",
        RENDERER,
        '    body = f"""<!doctype html>\n<html lang="en"><head>',
        '    css += WHY_CSS if pro else ""\n    body = f"""<!doctype html>\n<html lang="en"><head>',
        ROUTE + "test_the_head_of_the_page_is_the_same_in_both_modes_so_a_switch_without_a_reload_has_nothing_to_miss",
    ),
    (
        "the script is put on the page by the first selection, on a page loaded without it",
        RENDERER,
        "WHY_ONCLICK = (\"if(!window.whyToggle){const s=",
        "WHY_ONCLICK = (\"if(false){const s=",
        BROWSER + "test_a_page_loaded_in_default_mode_and_switched_to_pro_shows_nothing_stray_and_one_click_opens_the_panel",
    ),
    (
        "the script source is kept inert in the content, never run by the page",
        RENDERER,
        '<script type="text/plain" id="why-source">',
        '<script id="why-source">',
        ROUTE + "test_the_head_of_the_page_is_the_same_in_both_modes_so_a_switch_without_a_reload_has_nothing_to_miss",
    ),
    (
        "a closed panel shows nothing",
        RENDERER,
        ".row.todo-row .todo-why:not([open]) { display: none; }",
        ".row.todo-row .todo-why:not([open]) { display: block; }",
        BROWSER + "test_a_page_loaded_in_default_mode_and_switched_to_pro_shows_nothing_stray_and_one_click_opens_the_panel",
    ),
    (
        "the panel's own marker row is never shown",
        RENDERER,
        ".row.todo-row .todo-why > summary { display: none; }",
        ".row.todo-row .todo-why > summary { display: list-item; }",
        BROWSER + "test_the_same_by_keyboard_one_enter_opens_the_panel",
    ),
)
