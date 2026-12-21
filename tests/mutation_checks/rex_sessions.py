"""Mutation checks proving Rex session backend routing and safety invariants fail when broken."""

BACKEND = "tests/test_rex_backend.py::"
FLEET = "tests/test_rex_fleet.py::"
CHOICE = "tests/test_session_backend.py::"

CHECKS = (
    (
        "rex config selects rex in both default and pro modes",
        "src/assistant/session_backend.py",
        "    return chosen if chosen in BACKENDS else CMUX\n",
        "    return CMUX\n",
        CHOICE + "test_rex_config_selects_rex_in_both_default_and_pro_modes",
    ),
    (
        "rex env override takes precedence over config.json",
        "src/assistant/session_backend.py",
        "    if override in BACKENDS:\n        return override\n",
        "    if False:\n        return override\n",
        CHOICE + "test_env_override_takes_precedence_and_ignores_invalid_values",
    ),
    (
        "rex backend selection falls back to cmux when asking fails",
        "src/assistant/session_backend.py",
        "    except Exception:  # noqa: BLE001 - see the module's docstring\n        return CMUX\n",
        "    except Exception:  # noqa: BLE001 - see the module's docstring\n        return REX\n",
        CHOICE + "test_a_failure_while_asking_is_cmux_and_never_stops_the_script",
    ),
    (
        "only the exact words cmux and rex are a session backend setting",
        "src/assistant/mode.py",
        "    return chosen if chosen in SESSION_BACKENDS else None\n",
        "    return chosen or None\n",
        CHOICE + "test_a_setting_that_is_not_exactly_cmux_or_rex_is_no_setting",
    ),
    (
        "rex comms daemon paths follow the session backend choice",
        "bin/comms_lib.py",
        '            cmux_bin=Path(cmux_sessions.session_cli(env.get("CMUX_BIN", '
        '"/Applications/cmux.app/Contents/Resources/bin/cmux"))),\n',
        '            cmux_bin=Path(env.get("CMUX_BIN", "/Applications/cmux.app/Contents/Resources/bin/cmux")),\n',
        CHOICE + "test_the_comms_daemon_and_the_session_reader_follow_the_same_choice",
    ),
    (
        "rex doctor checks rex in cmux's place",
        "bin/assistant-doctor.py",
        "    if cmux_sessions.in_rex():\n        return check_rex(cmux)\n",
        "    if False:\n        return check_rex(cmux)\n",
        FLEET + "test_doctor_checks_rex_and_skips_copilot_cmux_hooks_in_rex_mode",
    ),
    (
        "rex doctor skips cmux copilot hooks check when sessions are kept in rex",
        "bin/assistant-doctor.py",
        "    if cmux_sessions.in_rex():\n"
        '        return Check("copilot cmux hooks", SKIP, core=False,\n',
        "    if False:\n"
        '        return Check("copilot cmux hooks", SKIP, core=False,\n',
        FLEET + "test_doctor_checks_rex_and_skips_copilot_cmux_hooks_in_rex_mode",
    ),
    (
        "rex work queue focus never raises the cmux app",
        "work_queue/server.py",
        '    for step in steps if in_rex else [*steps, ["open", "-b", "com.cmuxterm.app"]]:\n',
        '    for step in [*steps, ["open", "-b", "com.cmuxterm.app"]]:\n',
        FLEET + "test_work_queue_open_workspace_selects_rex_session_and_never_opens_cmux_app",
    ),
    (
        "rex backend derives stable UUID refs instead of positional indices",
        "bin/rex_backend.py",
        '            "id": _rex_uuid(sid), "ref": _stable_ref("workspace", sid), "index": ws_index,\n',
        '            "id": _rex_uuid(sid), "ref": f"workspace:{ws_index + 1}", "index": ws_index,\n',
        BACKEND + "test_refs_are_deterministic_and_never_shift_when_siblings_close_or_panes_split",
    ),
    (
        "rex backend launches new-workspace commands through a login interactive shell",
        "bin/rex_backend.py",
        '        args += ["--", shell, "-lic", command]\n',
        '        args += ["--", "sh", "-c", command]\n',
        BACKEND + "test_workspace_lifecycle_login_shell_cobra_safety_and_identify",
    ),
    (
        "rex backend labels new sessions via session.set_label to prevent Cobra flag injection",
        "bin/rex_backend.py",
        '    args = ["new", "--cwd", cwd, "--json"]\n',
        '    args = ["new", title, "--cwd", cwd, "--json"]\n',
        BACKEND + "test_workspace_lifecycle_login_shell_cobra_safety_and_identify",
    ),
    (
        "rex backend passes --autostart=false so checks never launch a server",
        "bin/rex_backend.py",
        '            [rex_bin(), "--autostart=false", *args],\n',
        '            [rex_bin(), *args],\n',
        BACKEND + "test_rex_strips_context_vars_and_passes_autostart_false",
    ),
    (
        "rex backend strips caller context env vars on non-identify commands",
        "bin/rex_backend.py",
        "        env = {k: v for k, v in os.environ.items() if k not in _CONTEXT_VARS}\n",
        "        env = dict(os.environ)\n",
        BACKEND + "test_rex_strips_context_vars_and_passes_autostart_false",
    ),
    (
        "rex backend refuses typing or reading when no surface or workspace is named",
        "bin/rex_backend.py",
        "    if not target and not workspace:\n        raise Failure(*_NO_SURFACE)\n",
        "",
        BACKEND + "test_tree_multi_window_multi_block_empty_session_and_non_terminal",
    ),
    (
        "rex backend refuses unknown keys instead of forwarding them",
        "bin/rex_backend.py",
        '        if not held:\n            raise Failure("invalid_params", f"Unknown key {key!r}")\n'
        '        rex_key = f"ctrl+{held.group(2)}"\n',
        '        rex_key = f"ctrl+{held.group(2)}" if held else str(key)\n',
        BACKEND + "test_read_screen_send_send_key_and_rpc",
    ),
    (
        "rex backend refuses to start a workspace in a nonexistent folder",
        "bin/rex_backend.py",
        "    if not os.path.isdir(cwd):\n",
        "    if False:\n",
        BACKEND + "test_workspace_lifecycle_login_shell_cobra_safety_and_identify",
    ),
    (
        "rex backend reports missing workspaces in cmux's exact error wording",
        "bin/rex_backend.py",
        '_NO_WORKSPACE = ("invalid_params", "Missing or invalid workspace_id")\n',
        '_NO_WORKSPACE = ("not_found", "No such workspace")\n',
        BACKEND + "test_tree_multi_window_multi_block_empty_session_and_non_terminal",
    ),
    (
        "rex identify returns not_found for a missing workspace so work queue responds 404",
        "bin/rex_backend.py",
        '        if ws is None:\n            raise Failure("not_found", f"Workspace ref not found: {workspace}")\n',
        '        if ws is None:\n            raise Failure(*_NO_WORKSPACE)\n',
        FLEET + "test_work_queue_open_workspace_selects_rex_session_and_never_opens_cmux_app",
    ),
    (
        "rex rpc workspace.list includes current_directory for workspace-watcher",
        "bin/rex_backend.py",
        '    if method == "workspace.list":\n        return _workspace_list(tree(details=True))\n',
        '    if method == "workspace.list":\n        return _workspace_list(tree(details=False))\n',
        BACKEND + "test_read_screen_send_send_key_and_rpc",
    ),
    (
        "rex send preserves flag-shaped payloads like --json and -- verbatim",
        "bin/rex_backend.py",
        '        is_send = bool(words) and words[0] == "send"\n',
        "        is_send = False\n",
        BACKEND + "test_read_screen_send_send_key_and_rpc",
    ),
    (
        "rex events emits workspace lifecycle events for category workspace",
        "bin/rex_backend.py",
        '    if category == "workspace":\n        _workspace_events(write, sleep=sleep, rounds=rounds)\n        return\n',
        '    if category == "workspace":\n        return\n',
        BACKEND + "test_events_agent_and_workspace_categories",
    ),
    (
        "rex events deduplicates repeated blocked states",
        "bin/rex_backend.py",
        '                if was_state != "blocked":\n',
        "                if True:\n",
        BACKEND + "test_events_agent_and_workspace_categories",
    ),
    (
        "rex events catches short turns via updated timestamp or transcript growth",
        "bin/rex_backend.py",
        '                    or (state == "done" and row["status_updated_at"] != was_updated)\n'
        '                    or row["transcript_size"] > was_size):\n',
        "                    ):\n",
        BACKEND + "test_events_agent_and_workspace_categories",
    ),
    (
        "rex backend prefers the chosen resume record over earlier records",
        "bin/rex_backend.py",
        '    return next((pair for pair in candidates if pair[0].get("chosen") is True), candidates[0])\n',
        "    return candidates[0]\n",
        BACKEND + "test_sessions_list_resume_parsing_and_surface_resume_show",
    ),
    (
        "rex events emits AskUserQuestion when blocked kind is question",
        "bin/rex_backend.py",
        '                    name = ("agent.hook.AskUserQuestion"\n'
        '                            if row.get("waiting_for") == "question"\n'
        '                            else "agent.hook.Notification")\n',
        '                    name = "agent.hook.Notification"\n',
        BACKEND + "test_events_agent_and_workspace_categories",
    ),
)
