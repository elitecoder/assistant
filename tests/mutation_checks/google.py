"""Checks for Gmail over IMAP (work_queue/gmail_imap.py, work_queue/inputs/gmail.py), Google Calendar from its secret
iCal address (work_queue/inputs/gcal.py, work_queue/ical_today.py), their secrets in the Keychain
(work_queue/keychain.py), linking them (bin/work-queue-setup.py), and the Gmail changes the server makes.

Every test they name talks to a fake Gmail IMAP server on 127.0.0.1, a fake `security`, and a fake calendar download,
so no mutant can reach real mail, a real calendar, or the real Keychain."""

IMAP = "work_queue/gmail_imap.py"
GM = "work_queue/inputs/gmail.py"
GC = "work_queue/inputs/gcal.py"
ICS = "work_queue/ical_today.py"
KC = "work_queue/keychain.py"
SU = "bin/work-queue-setup.py"
S = "work_queue/server.py"
G = "tests/test_work_queue_google.py::"
IN = "tests/test_work_queue_inputs.py::"
SE = "tests/test_work_queue_setup.py::"
A = "tests/test_work_queue_actions.py::"
EF = "tests/test_work_queue_effects.py::"
R = "tests/test_work_queue_refresh.py::"
RF = "work_queue/refresh.py"
UNLINKED = R + "test_an_unlinked_account_hides_no_other_accounts_mail_or_events"

CHECKS = (
    (
        "an unlinked Gmail account hides no other account's mail",
        RF,
        '        "gmail": each_account(gmail.rows, dict),\n',
        '        "gmail": lambda e: {a: gmail.rows(a) for a in e["accounts"]},\n',
        UNLINKED,
    ),
    (
        "an unlinked calendar hides no other account's events",
        RF,
        '        "calendar": each_account(gcal.rows, lambda found: [r for rows in found.values() for r in rows]),\n',
        '        "calendar": lambda e: [r for a in e["accounts"] for r in gcal.rows(a)],\n',
        UNLINKED,
    ),
    (
        "the page keeps the rows of the accounts that were read",
        RF,
        '        return exc.found\n',
        '        return None\n',
        UNLINKED,
    ),
    (
        "an unlinked account still shows as a problem when the others were read",
        RF,
        '            raise PartlyRead(combine(found), problems)\n',
        '            return combine(found)\n',
        UNLINKED,
    ),
    (
        "triage finds a partly read source by the name refresh gives it",
        RF,
        'LABELS = {"slack": "Slack", "github": "GitHub", "gmail": "Gmail", "calendar": "Calendar", "outlook": "Outlook"}',
        'LABELS = {"slack": "Slack", "github": "GitHub", "gmail": "Gmail mail", "calendar": "Calendar", "outlook": "Outlook"}',
        R + "test_triage_counts_gmail_as_read_only_when_every_account_was_read",
    ),
    (
        "a bug in one account's reader isn't reported as that account failing",
        RF,
        "            except FAILURES as exc:\n                problems.append(str(exc) or type(exc).__name__)\n",
        "            except Exception as exc:\n                problems.append(str(exc) or type(exc).__name__)\n",
        R + "test_a_bug_in_one_accounts_reader_isnt_reported_as_that_account_failing",
    ),
    (
        "triage keeps the verdicts of a source read for only some accounts",
        "work_queue/triage.py",
        "    return {src for src, key in SNAP_KEYS.items() if snap.get(key) is not None and src not in failed}\n",
        "    return {src for src, key in SNAP_KEYS.items() if snap.get(key) is not None}\n",
        "tests/test_work_queue_triage.py::"
        "test_a_source_read_for_only_some_accounts_keeps_its_verdicts_and_no_row_counts_as_gone",
    ),
    (
        "Since last night doesn't compare a source read for only some accounts",
        "work_queue/triage.py",
        "            for src, found in rows.items() if src in read}\n",
        "            for src, found in rows.items() if found is not None}\n",
        "tests/test_work_queue_triage.py::"
        "test_a_source_read_for_only_some_accounts_keeps_its_verdicts_and_no_row_counts_as_gone",
    ),
    (
        "when no account can be read, the status names every account's reason",
        RF,
        '            raise tools.SourceError("; ".join(problems))\n',
        '            raise tools.SourceError(problems[0])\n',
        UNLINKED,
    ),
    (
        "Gmail is reached over TLS at imap.gmail.com",
        IMAP,
        'HOST, PORT, TIMEOUT = "imap.gmail.com", 993, 60',
        'HOST, PORT, TIMEOUT = "imap.example.com", 993, 60',
        G + "test_gmail_connects_over_tls_to_imap_gmail_com",
    ),
    (
        "a refresh opens All Mail read-only",
        IMAP,
        '        self.run(f"opening {self.folders[flag]}", self.conn.select, quote(self.folders[flag]), not write)',
        '        self.run(f"opening {self.folders[flag]}", self.conn.select, quote(self.folders[flag]), False)',
        IN + "test_reading_gmail_changes_nothing_and_marks_nothing_read",
    ),
    (
        "a refresh reads a message's text without marking it read",
        GM,
        'lasts = box.fetch([uids[-1] for uids in by_thread.values()], f"UID BODY.PEEK[]<0.{PEEK}>")',
        'lasts = box.fetch([uids[-1] for uids in by_thread.values()], f"UID BODY[]<0.{PEEK}>")',
        IN + "test_reading_gmail_changes_nothing_and_marks_nothing_read",
    ),
    (
        "a refresh reads a subject without marking it read",
        GM,
        'SUBJECT = "BODY.PEEK[HEADER.FIELDS (SUBJECT)]"',
        'SUBJECT = "BODY[HEADER.FIELDS (SUBJECT)]"',
        IN + "test_reading_gmail_changes_nothing_and_marks_nothing_read",
    ),
    (
        "mail without \\Seen is unread",
        IMAP,
        '    if "\\\\Seen" not in flags:\n        labels.add("UNREAD")\n',
        '',
        IN + "test_gmail_rules_sort_each_conversation_and_build_trash_and_unsubscribe_data",
    ),
    (
        "mail with \\Flagged is starred",
        IMAP,
        '    if "\\\\Flagged" in flags:\n        labels.add("STARRED")\n',
        '',
        G + "test_a_fetch_answer_parses_labels_flags_dates_and_bodies",
    ),
    (
        "Gmail's categories come from its own search",
        IMAP,
        '                    out[uid]["labels"].add(f"CATEGORY_{category.upper()}")',
        '                    pass',
        IN + "test_gmail_rules_sort_each_conversation_and_build_trash_and_unsubscribe_data",
    ),
    (
        "an attachment is never a message's text",
        GM,
        '    if part.get_content_disposition() == "attachment":\n        return ""\n',
        '',
        IN + "test_gmail_rules_sort_each_conversation_and_build_trash_and_unsubscribe_data",
    ),
    (
        "an encoded subject is decoded",
        GM,
        '    return str(policy.default.header_factory(AS_TEXT, re.sub(r"\\r?\\n(?=[ \\t])", "", value)))',
        '    return re.sub(r"\\r?\\n(?=[ \\t])", "", value)',
        IN + "test_gmail_rules_sort_each_conversation_and_build_trash_and_unsubscribe_data",
    ),
    (
        "a header in raw UTF-8 reads intact",
        GM,
        '    return message_from_bytes(raw, policy=AS_SENT)',
        '    return message_from_bytes(raw)',
        IN + "test_headers_in_raw_utf8_or_encoded_words_read_as_gmail_shows_them",
    ),
    (
        "addresses read as they were written",
        GM,
        '    return message_from_bytes(raw, policy=AS_SENT)',
        '    return message_from_bytes(raw, policy=policy.default)',
        IN + "test_addresses_read_as_they_were_written",
    ),
    (
        "a restore is verified only once the mail is in the inbox",
        S,
        '("INBOX" if undo else "TRASH") in labels for mid in ids)',
        '("TRASH" in labels) != undo for mid in ids)',
        EF + "test_a_restore_that_leaves_the_mail_outside_the_inbox_is_not_verified",
    ),
    (
        "an answer missing a message's ids is an error",
        IMAP,
        '        if short := [uid for uid, m in found.items() if not {"msgid", "thrid", "date"} <= m.keys()]:',
        '        if short := []:',
        G + "test_an_answer_that_leaves_out_a_messages_ids_or_date_is_an_error",
    ),
    (
        "a date that can't be read is an error",
        IMAP,
        '            except ValueError as exc:\n                raise tools.SourceError(f"Gmail sent a date it can\'t read',
        '            except ValueError as exc:\n                raise ValueError(f"Gmail sent a date it can\'t read',
        G + "test_a_date_gmail_sends_that_cant_be_read_is_an_error",
    ),
    (
        "the inbox label goes unquoted, as Gmail writes it",
        IMAP,
        '            item, value = f"{sign}X-GM-LABELS", f"({next(k for k, v in SYSTEM.items() if v == label)})"',
        '            item, value = f"{sign}X-GM-LABELS", f"({quote(next(k for k, v in SYSTEM.items() if v == label))})"',
        A + "test_archive_acts_on_the_whole_thread_then_confirms_every_message_left_the_inbox",
    ),
    (
        "an unchanged conversation isn't read again",
        GM,
        '                if tid in prev and sorted(prev[tid]["msg_ids"]) == sorted(ids)',
        '                if False and sorted(prev[tid]["msg_ids"]) == sorted(ids)',
        IN + "test_gmail_reuses_unchanged_conversations_and_refuses_a_truncated_read",
    ),
    (
        "a refresh refuses more mail than it can read",
        GM,
        '    if len(found) > LIMIT:',
        '    if False:',
        IN + "test_gmail_reuses_unchanged_conversations_and_refuses_a_truncated_read",
    ),
    (
        "a Gmail id must be hex",
        IMAP,
        '    if not isinstance(gmail_id, str) or not HEX.fullmatch(gmail_id):',
        '    if not isinstance(gmail_id, str):',
        G + "test_uids_go_as_ranges_and_ids_must_be_gmails_hex_ids",
    ),
    (
        "a wrong app password says to link again",
        IMAP,
        'f"then run {keychain.link_command(keychain.GMAIL, self.account)}") from exc',
        'f"then try again") from exc',
        G + "test_a_wrong_app_password_says_to_link_again_and_never_shows_the_password",
    ),
    (
        "OR searches stay short",
        IMAP,
        '            out += self.search(*any_of("X-GM-MSGID", ids[n:n + ANY]))',
        '            out += self.search(*any_of("X-GM-MSGID", ids))',
        EF + "test_a_conversation_of_hundreds_of_messages_is_trashed_and_recorded_as_a_count",
    ),
    (
        "saving a secret keeps it off the command line",
        KC,
        '    r = security(["-i"], f\'add-generic-password -U -s {service} -a "{account}" -w "{secret}"\\n\')',
        '    r = security(["add-generic-password", "-U", "-s", service, "-a", account, "-w", secret])',
        G + "test_a_secret_is_saved_read_and_removed_without_ever_being_on_a_command_line",
    ),
    (
        "a secret security can't quote is refused",
        KC,
        '    if UNQUOTABLE.search(secret) or UNQUOTABLE.search(account) or not secret or not account:',
        '    if not secret or not account:',
        G + "test_a_secret_or_account_security_can_not_quote_is_refused_before_anything_runs",
    ),
    (
        "a missing Keychain item names the link command",
        KC,
        '    if r.returncode == NOT_FOUND:\n        return missing(service, account)\n',
        '',
        G + "test_a_missing_item_names_the_command_that_adds_it",
    ),
    (
        "a calendar download error never shows the address",
        GC,
        '.replace(url, "its secret address")',
        '',
        G + "test_a_calendar_download_that_fails_says_why_without_the_secret_address",
    ),
    (
        "an occurrence of a repeating event links to that occurrence",
        ICS,
        '    if uid in repeats:',
        '    if False:',
        G + "test_calendar_lists_todays_events_with_repeats_all_day_events_and_your_answers",
    ),
    (
        "a cancelled event isn't listed",
        ICS,
        '              if str(e.get("STATUS", "")).upper() != "CANCELLED"]',
        '              ]',
        G + "test_calendar_lists_todays_events_with_repeats_all_day_events_and_your_answers",
    ),
    (
        "an event you declined says so",
        ICS,
        '    return any(str(a).lower() == f"mailto:{account.lower()}"',
        '    return False and any(str(a).lower() == f"mailto:{account.lower()}"',
        G + "test_calendar_lists_todays_events_with_repeats_all_day_events_and_your_answers",
    ),
    (
        "the calendar shows only your local day",
        ICS,
        'between(start, local(today + timedelta(days=1)))',
        'between(start, local(today + timedelta(days=2)))',
        G + "test_calendar_lists_todays_events_with_repeats_all_day_events_and_your_answers",
    ),
    (
        "the calendar shows at most 50 events",
        ICS,
        'for e in events[:MAX]]',
        'for e in events]',
        G + "test_a_day_with_more_than_50_events_shows_the_first_50",
    ),
    (
        "an event link shortens a Gmail address as Google does",
        ICS,
        '            calendar = calendar[:-len(long)] + short',
        '            pass',
        G + "test_the_calendar_link_shortens_gmail_and_group_addresses",
    ),
    (
        "link tries a secret before it keeps it",
        SU,
        '            GOOGLE_PROBE[name](account, secret)\n            keychain.save(SECRETS[name], account, secret)\n',
        '            keychain.save(SECRETS[name], account, secret)\n            GOOGLE_PROBE[name](account, secret)\n',
        SE + "test_a_gmail_link_that_fails_keeps_nothing",
    ),
    (
        "linking another account keeps the first",
        SU,
        '        doc[name] = {"accounts": list(dict.fromkeys([*saved, account]))}',
        '        doc[name] = {"accounts": [account]}',
        SE + "test_linking_another_account_keeps_the_first_and_with_no_account_links_the_saved_ones",
    ),
    (
        "status names each account with no Keychain item",
        SU,
        '        elif missing := without_secret(name, doc[name]):',
        '        elif False:',
        SE + "test_status_says_what_each_source_needs_without_signing_in",
    ),
    (
        "unlink removes the Keychain item",
        SU,
        '            keychain.delete(SECRETS[name], account)',
        '            pass',
        SE + "test_unlinking_one_google_account_removes_its_secret_and_keeps_the_others",
    ),
    (
        "a connection that breaks during a change is unknown, not failed",
        S,
        '    except gmail_imap.Lost:\n        effects.finish(ef, "unknown", error="network")\n',
        '    except gmail_imap.Lost:\n        effects.finish(ef, "failed", error="tool failed")\n',
        EF + "test_a_failed_or_unconfirmed_gmail_action_still_gets_its_result",
    ),
    (
        "Trash moves every message in the conversation",
        S,
        '            box.move(uids, "INBOX" if undo else gmail_imap.TRASH)',
        '            box.move(uids[:1], "INBOX" if undo else gmail_imap.TRASH)',
        EF + "test_a_trash_records_one_effect_per_conversation_authorized_by_its_decision",
    ),
    (
        "an undo looks for the mail in Trash",
        S,
        '        box.open(gmail_imap.TRASH if undo else gmail_imap.ALL, write=True)',
        '        box.open(gmail_imap.ALL, write=True)',
        EF + "test_putting_a_trashed_conversation_back_is_linked_to_the_trash_it_reverses",
    ),
    (
        "a conversation Gmail no longer has is not a success",
        S,
        '            if not uids:\n                raise tools.SourceError("the conversation isn\'t in All Mail anymore")\n',
        '',
        A + "test_a_change_gmail_refuses_is_an_error_and_isnt_read_back",
    ),
)
