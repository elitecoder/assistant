#!/usr/bin/env python3
"""
render-assistant-page.py — single Renderer.

Reads ~/.claude/cache/world.json (Scanner output) and emits
~/.claude/assistant-dashboard.html with two tabs:
  [Decisions]  awaiting cards · activity feed · live sessions · direct talk
  [TODOs]      P0/P1 / P2/P3 / completed sections

Replaces render-decisions-dashboard.py + render-todo.py. One LaunchAgent.
Tab switch is client-side (URL hash). Auto-refresh meta-tag every 15s.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape as e
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path(os.environ["HOME"])
REPO = Path(__file__).resolve().parents[1]  # repo root (src/ for the connector base)
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "bin"))  # loaded by path (tests/drive_dashboard_overview.py)
sys.path.insert(1, str(REPO))

import agent_session  # noqa: E402
from assistant import apitoken
from assistant import brief as brief_store
from assistant import failwatch
from assistant import mode
from assistant import session_guidance
from work_queue import config as work_queue_config

WORLD_PATH = HOME / ".claude/cache/world.json"
ASSISTANT_STATE = HOME / ".claude/cache/assistant-state.json"
LEGACY_TRIAGE_STATE = HOME / ".claude/cache/triage-state.json"
OBSERVER_REPORT = HOME / ".assistant/observer-latest-report.json"
RECEIPTS_DIR = HOME / ".assistant/receipts"
DASHBOARD_HTML = HOME / ".claude/assistant-dashboard.html"
TODO_HTML = HOME / ".claude/assistant-todo.html"  # legacy redirect

ACTIVITY_HOURS = 24
FEED_LIMIT = 30  # was 80 — kept overflowing the page
NOISE_EVENT_KINDS = {"pulse-rollup", "heartbeat", "tick", "noop", "worker-heartbeat-stale"}
LIVE_SESSIONS_LIMIT = 20
OVERVIEW_FRESH_SECONDS = 600
OVERVIEW_VERDICT_KEEP_SECONDS = 6 * 3600
OVERVIEW_VISIBLE_CARDS = 4


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def age_str(seconds):
    if seconds is None:
        return "?"
    s = int(seconds)
    if s < 0:
        return "future"
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def shorten_cwd(cwd, max_len=38):
    s = (cwd or "").replace(f"{HOME}/", "~/")
    if len(s) > max_len:
        s = "…" + s[-(max_len - 1):]
    return s


def first_ws_ref(touches):
    for t in touches or []:
        if isinstance(t, str):
            ref = t
        elif isinstance(t, dict):
            ref = t.get("ref", "")
        else:
            ref = ""
        if isinstance(ref, str) and ref.startswith("workspace:"):
            return ref
    return None


def load_assistant_state():
    """Read the Assistant's pulse output. Falls back to the legacy
    `triage-state.json` path if the new file isn't there yet — until the live
    Assistant has run one pulse on the renamed prompt, the old path may still
    be the only one populated."""
    for path in (ASSISTANT_STATE, LEGACY_TRIAGE_STATE):
        try:
            return json.loads(path.read_text())
        except Exception:
            continue
    return {}


def _assistant_generated_at(state):
    meta = state.get("_meta")
    return state.get("generated_at") or (meta.get("generated_at") if isinstance(meta, dict) else None)


def render_awaiting(world, state=None):
    """Render requests by confidence; preserve stale entries as inert history."""
    ts = load_assistant_state() if state is None else state
    generated_at = _assistant_generated_at(ts)
    fresh = _overview_fresh(_overview_timestamp(generated_at), utc_now().timestamp())
    warning = (
        f'<p class="snapshot-status" id="saved-requests-warning"{" hidden" if fresh else ""}>'
        f'Historical requests from {e(str(generated_at or "an unknown date"))}; '
        'current need and workspace references are unverified. '
        'Saved references are not current action targets.</p>')
    awaiting = list(ts.get("awaiting_input") or [])
    awaiting.sort(key=lambda a: a.get("confidence") or 0, reverse=True)
    if not awaiting:
        message = ("No decisions awaiting your input." if fresh else
                   "No saved requests available; current requests are unverified.")
        return warning + f'<div class="empty">{message}</div>', 0
    cards = [warning]
    for a in awaiting:
        tier = (a.get("tier") or "T3").upper()
        tier_lower = tier.lower()
        scope = ""
        for t in a.get("touches") or []:
            # tolerate {ref, name, type} dicts AND bare ref strings (newer
            # Assistant prompt sometimes emits the latter)
            if isinstance(t, str):
                scope = t
            elif isinstance(t, dict):
                scope = t.get("name") or t.get("ref") or ""
            if scope:
                break
        ws_ref = first_ws_ref(a.get("touches"))
        button = ""
        if ws_ref and fresh:
            button = (
                f'<div class="buttons">'
                f'<button class="btn" data-ws="{e(ws_ref)}" onclick="openWs(this)">'
                f'Open {e(ws_ref)}</button></div>'
            )
        elif ws_ref:
            button = f'<div class="meta">Saved reference: {e(ws_ref)}</div>'
        alts = a.get("alt_actions") or []
        alts_html = ""
        if alts:
            alts_html = '<div class="alts">Alts: ' + " · ".join(
                f"<code>{e(s[:120])}</code>" for s in alts[:4]
            ) + "</div>"
        conf = a.get("confidence") or 0
        cards.append(f"""
<div class="card {tier_lower}">
  <div class="pills">
    <span class="pill {tier_lower}">{tier}</span>
    <span class="pill scope">{e(scope)}</span>
    <span class="age">conf {conf:.2f}</span>
  </div>
  <div class="action">{e(a.get('title', ''))}</div>
  <div class="reason">{e(a.get('detail', ''))}</div>
  {alts_html}
  {button}
</div>""")
    return "".join(cards), len(awaiting)


def render_decisions(world):
    """Decisions feed — read from the durable action ledger at
    ~/.assistant/actions-ledger.jsonl. Shows ONLY state-changing decisions
    (the Assistant did something, didn't just observe). Newest first.

    Bookkeeping kinds (heartbeat, observer-cache writes, no-op pulses) are
    filtered out. Each row is one decision: what was decided, against what,
    why (evidence), how it turned out.
    """
    LEDGER_PATH = HOME / ".assistant/actions-ledger.jsonl"
    DECISION_KINDS = {
        "dispatch", "status-flip", "cleanup", "close-workspace",
        "merge-pr", "nudge", "emit-card", "purge-awaiting",
    }
    # Bookkeeping/internal kinds we explicitly DON'T show
    SKIP_KINDS = {"test", "heartbeat", "observer-write", "summary-update"}

    rows = []
    if LEDGER_PATH.exists():
        # Read tail — last ~500 entries is plenty for a 24h window
        try:
            with open(LEDGER_PATH) as f:
                lines = f.readlines()[-500:]
        except Exception:
            lines = []
        cutoff = datetime.now(timezone.utc) - timedelta(hours=ACTIVITY_HOURS)
        for line in lines:
            try:
                d = json.loads(line)
            except Exception:
                continue
            ts = parse_iso(d.get("ts"))
            if not ts or ts < cutoff:
                continue
            kind = d.get("kind", "")
            if kind in SKIP_KINDS:
                continue
            if DECISION_KINDS and kind not in DECISION_KINDS:
                # Unknown kind — show it anyway in case it's a new decision
                # type, but tag T?. Cheap forward-compat.
                pass
            rows.append({
                "ts": ts,
                "kind": kind,
                "key": d.get("key", ""),
                "ws": d.get("ws_ref") or "",
                "td": d.get("td") or "",
                "evidence": (d.get("evidence") or "")[:240],
                "outcome": d.get("outcome", "verified"),
                "pulse_idx": d.get("pulse_idx", 0),
                "verdict": d.get("verdict") or {},
            })

    rows.sort(key=lambda r: r["ts"], reverse=True)
    rows = rows[:FEED_LIMIT]

    if not rows:
        note = ""
        if not mode.job_settings()["decisions"]:
            try:
                still_open = bool(brief_store.read_current_queue())
            except (OSError, ValueError, TypeError, OverflowError):
                still_open = False
            if still_open:
                note = ('<p class="job-off" data-job="decisions"><strong>Decisions are off.</strong> '
                        'Older ones still open are under Awaiting your input.</p>')
        return (f'<div class="empty">No decisions in the last {ACTIVITY_HOURS}h. (ledger: {LEDGER_PATH})</div>'
                + note), 0

    # Render
    out = ['<div class="feed">']
    for r in rows:
        outcome_cls = {
            "verified": "ok",
            "failed": "fail",
            "skipped": "skip",
            "rejected": "fail",
        }.get(r["outcome"], "ok")
        outcome_glyph = {
            "verified": "✓",
            "failed": "✗",
            "skipped": "⊘",
            "rejected": "⊘",
        }.get(r["outcome"], "·")
        scope_parts = []
        if r["ws"]:
            scope_parts.append(r["ws"])
        if r["td"]:
            scope_parts.append(r["td"])
        scope = " · ".join(scope_parts)
        # The "decision" line is: kind on scope — outcome
        # Below: evidence (the WHY)
        applied = (r["verdict"] or {}).get("applied_lessons") or []
        applied_html = ""
        if applied:
            applied_html = f' <span class="lesson">📖 {e(", ".join(applied))}</span>'
        out.append(f"""
<div class="row decision outcome-{outcome_cls}">
  <span class="ts">{r['ts'].strftime('%H:%M:%S')}</span>
  <span class="kind kind-{e(r['kind'])}">{e(r['kind'])}</span>
  <span class="scope">{e(scope) or '—'}</span>
  <span class="outcome-glyph">{outcome_glyph}</span>
  <span class="evidence" title="{e(r['evidence'])}">{e(r['evidence'])}{applied_html}</span>
  <span class="pulse">#p{r['pulse_idx']}</span>
</div>""")
    out.append("</div>")
    return "".join(out), len(rows)


# Back-compat: callers still reference render_activity
render_activity = render_decisions


_ERROR_PATTERNS = (
    "api error:", "connectionrefused", "security token", "expired",
    "529", "overloaded_error", "context window",
)


def render_live_sessions(world):
    now = utc_now()
    sessions = []
    errored_hidden = 0
    for sess in world.get("live_sessions", []):
        if sess.get("is_cron"):
            continue
        la = sess.get("last_assistant") or {}
        lu = sess.get("last_user") or {}
        cands = []
        if lu.get("ts"):
            cands.append(("user", parse_iso(lu.get("ts")), lu.get("text", "")))
        if la.get("ts"):
            cands.append(("assistant", parse_iso(la.get("ts")), la.get("text", "")))
        if not cands:
            continue
        role, ts, text = max(cands, key=lambda c: c[1] or now)
        age_sec = int((now - ts).total_seconds()) if ts else None
        # Errored / dead-pending: API error in the last assistant text + idle >5min.
        # These already surface as awaiting cards via the Assistant; don't double-list.
        text_lower = (text or "").lower()
        is_errored = any(p in text_lower for p in _ERROR_PATTERNS) and (age_sec or 0) > 300
        if is_errored:
            errored_hidden += 1
            continue
        sessions.append({
            "ws_ref": sess.get("ws_ref"),
            "ws_title": sess.get("ws_title", ""),
            "cwd": sess.get("cwd") or "",
            "role": role, "ts": ts, "text": text or "",
            "age_sec": age_sec,
            "user_unanswered": sess.get("user_unanswered"),
            "queue_pending": sess.get("queue_pending", 0),
        })
    sessions.sort(key=lambda s: s["ts"] or now, reverse=True)
    sessions = sessions[:LIVE_SESSIONS_LIMIT]
    if not sessions:
        empty_msg = (
            f'<div class="empty">No active sessions. {errored_hidden} errored sessions hidden — see Awaiting cards above.</div>'
            if errored_hidden else
            '<div class="empty">No open sessions.</div>'
        )
        return empty_msg, 0
    rows = ['<div class="feed">']
    for s in sessions:
        age = s["age_sec"] or 999999
        if age < 300: pill = '<span class="pill t1">live</span>'
        elif age < 1800: pill = '<span class="pill t1">recent</span>'
        elif age < 7200: pill = '<span class="pill t2">idle</span>'
        else: pill = '<span class="pill scope">quiet</span>'
        unans = '<span class="pill held">unanswered</span>' if s["user_unanswered"] else ""
        queued = f'<span class="pill t2">queued {s["queue_pending"]}</span>' if s["queue_pending"] else ""
        role_pill = '<span class="pill t0">→ said</span>' if s["role"] == "assistant" else '<span class="pill held">← you</span>'
        ws = s["ws_ref"] or "—"
        # Pills must not wrap; keep label compact. Full cwd in the tooltip.
        scope_label = ws
        text = e(s["text"][:280])
        rows.append(f"""
<div class="row kind-proposal">
  <span class="ts">{age_str(age)} ago</span>
  <span class="pill scope" title="{e(s['cwd'])}">{e(scope_label)}</span>
  <span class="action-text" title="{text}">{role_pill} {text}</span>
  <span class="outcome">{pill} {unans} {queued}</span>
</div>""")
    rows.append("</div>")
    if errored_hidden:
        rows.append(
            f'<div class="meta" style="margin-top:8px;font-size:10px;">'
            f'{errored_hidden} errored / API-broken session(s) hidden — see Awaiting cards above.'
            f'</div>'
        )
    return "".join(rows), len(sessions)


def render_mode_switch(pro: bool, error: str | None = None) -> str:
    state, verb, target = ("on", "off", "default") if pro else ("off", "on", "pro")
    problem = (f'<p class="mode-error" role="alert">Your settings file can\'t be read, so '
               f'Assistant uses default mode. Fix it to switch modes: {e(error)}</p>'
               if error else "")
    return (f'<div class="mode-switch" data-mode="{"pro" if pro else "default"}">'
            f'<p><strong>Pro mode is {state}.</strong> Pro mode adds the Notifications, Decisions, '
            'Background work, and Connected apps tabs, goals, and the /goal, /attend, /back-off, '
            f'and /lesson skills.</p>{problem}'
            f'<button class="btn" id="mode-toggle" onclick="setMode(\'{target}\')">Turn Pro mode {verb}</button> '
            '<span class="meta" id="mode-status" role="status"></span></div>')


def render_observer_setting() -> str:
    """Settings line that says whether the Observer is on and how to change it."""
    if mode.observer_enabled():
        return ('<p class="observer-setting" data-observer="on"><strong>The Observer is on.</strong> '
                'It checks each changed workspace when the pulse runs with '
                '<code>ASSISTANT_WATCHER=1</code>. To turn it off, set <code>"enabled"</code> to '
                '<code>false</code> in <code>~/.assistant/config.json</code>.</p>')
    return ('<p class="observer-setting" data-observer="off"><strong>The Observer is off.</strong> '
            "It's off by default, so no model checks your workspaces and each keeps its last "
            'verdict. To turn it on, set <code>{"observer": {"enabled": true}}</code> in '
            '<code>~/.assistant/config.json</code> and run the pulse with '
            '<code>ASSISTANT_WATCHER=1</code>.</p>')


# Plain-words copy for the three jobs that are off until someone turns them on:
# the name with its verb, what it did, "it" or "them" for the sentence after,
# and what to expect once it is on.
JOB_COPY = {
    "decisions": ("Decisions are", "Assistant no longer turns GitHub and session events into a decision list.",
                  "them", "New ones appear from Assistant's next check."),
    "brief": ("The morning brief is", "Assistant no longer saves a brief each morning.",
              "it", "A new one is saved each morning, at the first check after {wake}."),
    "planner": ("The goals planner is", "Assistant no longer plans next steps for your goals or records their progress.",
                "it", "It plans a next step for a stalled goal at Assistant's next check."),
}


def _wake_label() -> str:
    hour = brief_store.wake_hour()
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def _job_turn_on(job: str) -> str:
    return (f'add <code>"jobs": {{"{job}": true}}</code> to <code>~/.assistant/config.json</code>, '
            f'next to <code>"mode"</code>. Write <code>true</code> without quotes. '
            f"It takes effect at Assistant's next check")


# Short notices for the Notifications tab; the steps live under Settings.
SEE_SETTINGS = "under Settings and background services"


def decisions_off_notice(open_ones: bool) -> str:
    if open_ones:
        body = ("<strong>Decisions are off.</strong> No new ones are being created; these were made "
                f"earlier. How to turn them on is {SEE_SETTINGS}.")
    else:
        body = ("<strong>Decisions are off.</strong> Nothing new is listed here, and Completed actions "
                f"and Other updates get no new entries. How to turn them on is {SEE_SETTINGS}.")
    return f'<p class="job-off" data-job="decisions">{body}</p>'


def brief_off_notice() -> str:
    return ('<p class="job-off" data-job="brief"><strong>The morning brief is off.</strong> This tab is a '
            'live summary of your open notifications; no copy is saved each morning. '
            f'How to turn it on is {SEE_SETTINGS}.</p>')


def render_job_settings() -> str:
    """One settings line per opt-in job: name, on or off, and the setting."""
    settings = mode.job_settings()
    lines = []
    for job in mode.JOBS:
        name, did, pronoun, expect = JOB_COPY[job]
        ignored = mode.ignored_job_value(job)
        if settings[job]:
            lines.append(f'<p class="job-setting" data-job="{job}" data-state="on"><strong>{name} on.</strong> '
                         f'{expect.format(wake=_wake_label())} To turn {pronoun} off, set <code>"{job}"</code> to '
                         f'<code>false</code> under <code>"jobs"</code> in <code>~/.assistant/config.json</code>.</p>')
        elif ignored is not None:
            lines.append(f'<p class="job-setting" data-job="{job}" data-state="off" data-ignored="true">'
                         f'<strong>{name} off.</strong> <code>"{job}"</code> is set to <code>{e(ignored)}</code> '
                         f'in <code>~/.assistant/config.json</code>. Only <code>true</code> or <code>false</code> '
                         f'without quotes is read, so {name[0].lower() + name[1:]} off.</p>')
        else:
            lines.append(f'<p class="job-setting" data-job="{job}" data-state="off"><strong>{name} off.</strong> '
                         f'{did} To turn {pronoun} on, {_job_turn_on(job)}.</p>')
    return "".join(lines)


def no_workspace_summaries() -> str:
    if mode.observer_enabled():
        return '<div class="muted">No observer summaries yet — waiting for first pulse.</div>'
    return ('<div class="muted">No workspace summaries. The Observer is off, so none are written. '
            'Settings and background services says how to turn it on.</div>')


def render_restart_alert() -> str:
    """A top-of-page alert while an update couldn't restart a service."""
    try:
        labels = (HOME / ".assistant/service-restart-failed").read_text().split()
    except OSError:
        return ""
    return ('<div class="pulse-health pulse-bad" role="alert">'
            '<span class="pulse-dot"></span>'
            f'<span class="pulse-text">An update couldn\'t restart {e(", ".join(labels))}, so it '
            'still runs old code. The hourly update retries; run ./install.sh --apply to '
            'retry now.</span></div>')


FAILURE_NAMES = {
    "self-update": "Self-update",
    "dashboard-render": "Refreshing this page",
    "model:lessons": "Lesson extraction",
    "model:strategist": "The strategist",
    "model:narrator": "The morning brief",
    "model:observer-audit": "The Observer audit",
    "model:triage": "Triage",
    "model:work_queue": "The Work queue refresh",
    "model:slack_focus": "The Slack tab refresh",
}
MERGE_CHECK = "ready-for-merge:"
FAILURE_LINES_SHOWN = 2
# Model jobs that can't know their model before the call, so a fix to the
# model can't lift their pause by itself.
PAUSE_NEEDS_RESET = ("model:observer-audit",)


def _failure_time(ts: float, now: float) -> str:
    """Local time: just the clock today, the weekday within the week, and the
    date as well once it is more than 6 days away."""
    when, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(now)
    days = abs((when.date() - today.date()).days)
    if days == 0:
        return when.strftime("%H:%M")
    return when.strftime("%A %H:%M" if days <= 6 else "%A %-d %B %H:%M")


def _clean_error(sample: str) -> str:
    """The saved error, shortened for a person: JSON blocks removed, at most 100 characters."""
    text = str(sample)
    while True:
        shorter = re.sub(r"\{[^{}]*\}", "", text)
        if shorter == text:
            break
        text = shorter
    text = " ".join(text.split()).rstrip(" .:")
    if len(text) > 100:
        text = text[:99].rstrip() + "…"
    return text or "no details were given"


def _merge_check_line(rows: list[dict], world: dict) -> str:
    """One line for every session flagged ready to merge with no pull request.
    Sessions are named only when every one of them has a title, so the line
    never reads as if only the named ones were affected."""
    titles = {}
    for w in world.get("workspaces", []) or []:
        if not isinstance(w, dict):
            continue
        ref = w.get("ws_ref") or w.get("ref") or w.get("workspace_ref")
        if ref and w.get("title"):
            titles[ref] = " ".join(str(w["title"]).split())[:60]
    refs = [r["component"][len(MERGE_CHECK):] for r in rows]
    n = len(rows)
    sessions = f"{n} session{'s' if n != 1 else ''}"
    if n <= 3 and all(ref in titles for ref in refs):
        sessions += f" ({', '.join(titles[ref] for ref in refs)})"
    lack = "it has no" if n == 1 else "neither has a" if n == 2 else "none of them has a"
    return (f"Assistant has flagged {sessions} as ready to merge, but {lack} pull request linked. "
            f"Open {'the session' if n == 1 else 'each session'} and link its pull request, "
            "or tell it the work isn't ready.")


def _failure_line(row: dict, now: float) -> tuple[int, str]:
    """(weight, html) for one repeating failure."""
    component = str(row.get("component", ""))
    name = FAILURE_NAMES.get(component) or f"A background job ({component.rsplit(':', 1)[-1]})"
    streak = int(row["streak"])
    since = _failure_time(float(row.get("streak_first_ts") or row["first_ts"]), now)
    html = e(f"{name} has failed {streak} times in a row since {since}. "
             f"The error was: {_clean_error(row.get('sample', ''))}.")
    until = failwatch.pause_in_force(row, now)
    if until and component == "self-update":
        # sys.executable is the interpreter the services run under: it is the
        # one rendering this page.
        command = f"{shlex.quote(sys.executable)} {shlex.quote(str(REPO / 'bin/self_update.py'))} --force"
        html += (e(f" It tries again by itself at {_failure_time(until, now)}, or as soon as the branch "
                   "or remote it updates from changes. To try now, run ")
                 + f"<code>{e(command)}</code>" + e(" in a terminal."))
    elif until:
        html += e(f" It tries again at {_failure_time(until, now)}. "
                  "You don't need to do anything unless it keeps failing.")
        if component in PAUSE_NEEDS_RESET:
            html += e(" If you've fixed the cause, delete ~/.assistant/failures.json "
                      "and it tries again at its next run.")
    return streak, html


def render_failure_alerts(now: float | None = None, world: dict | None = None) -> str:
    """One top-of-page box for failures that keep happening the same way: what
    failed, how many times in a row, since when, the error, and what happens
    next. Merge checks with no pull request share one line. Two lines show; the
    rest are in a closed <details>. Never raises: a bad row is left out, and on
    any other error the page simply has no box."""
    try:
        now = datetime.now().timestamp() if now is None else now
        merge, items = [], []
        for row in failwatch.repeated(now=now, limit=200):
            try:
                if str(row.get("component", "")).startswith(MERGE_CHECK):
                    merge.append({**row, "streak": int(row["streak"])})
                else:
                    items.append(_failure_line(row, now))
            except Exception:  # noqa: BLE001 — a corrupt row is skipped, the rest still show
                continue
        if merge:
            items.append((sum(r["streak"] for r in merge),
                          e(_merge_check_line(merge, world if isinstance(world, dict) else {}))))
        if not items:
            return ""
        items.sort(key=lambda item: -item[0])
        shown = "<br>".join(html for _, html in items[:FAILURE_LINES_SHOWN])
        rest = items[FAILURE_LINES_SHOWN:]
        if rest:
            # The key lets the page reopen this after its 15-second refresh, like its other folds.
            shown += ('<details data-context-key="repeated-failures"><summary>'
                      + e(f"and {len(rest)} more that keep repeating") + "</summary>"
                      + "<br>".join(html for _, html in rest) + "</details>")
        return ('<div class="pulse-health pulse-bad" role="alert" data-failure="repeated">'
                f'<span class="pulse-dot"></span><span class="pulse-text">{shown}</span></div>')
    except Exception:  # noqa: BLE001 — the failure box must never take the page down
        return ""


def render_log_trim_notice() -> str:
    """Top-of-page notices about log trimming: the 24-hour notice before the
    first trim, or why trimming is off or waiting. They sit above the tab bar so
    they show on every tab in both modes; the same cards also stay in the
    Awaiting input list. Amber, not the red error style."""
    cards = load_assistant_state().get("awaiting_input") or []
    bars = []
    for card in cards:
        if isinstance(card, dict) and card.get("key") in ("log-trim-notice", "log-trim-problem"):
            bars.append('<div class="pulse-health pulse-warn log-trim-notice" role="status">'
                        '<span class="pulse-dot"></span>'
                        f'<span class="pulse-text"><strong>{e(card.get("title") or "Log trimming")}</strong> '
                        f'{e(card.get("detail") or "")}</span></div>')
    return "".join(bars)


def render_metering_stats():
    """Fleet behavior tiles from the last 7 days of the pulse metering
    log (~/.assistant/metrics.jsonl, written by pulse.py each pulse):
    Observer calls/day, verdict-change rate, skip rate.
    The aggregation math AND the log path live in bin/metering.py (single
    source of truth, shared with the pulse); any failure — no log yet,
    module missing, aggregate missing a key — degrades to an empty string,
    never a broken page. The tile-row f-string subscripts agg, so it MUST
    stay inside the try: a KeyError here would otherwise kill the whole
    dashboard render."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import metering  # noqa: PLC0415
        agg = metering.aggregate(
            metering.read_metrics(metering.metrics_path()),
            now=int(utc_now().timestamp()),
            window_days=7,
            cost_rows=metering.read_cost_ledger(),
        )
        if not agg.get("n_pulses"):
            return ""
        return f"""
<div class="stats">
  <div class="stat"><div class="v">{agg['observer_calls_per_day']:.0f}</div><div class="k">Summary requests per day</div></div>
  <div class="stat"><div class="v">{agg['verdict_change_rate'] * 100:.0f}%</div><div class="k">Checks that changed a status</div></div>
  <div class="stat"><div class="v">{agg['skip_rate'] * 100:.0f}%</div><div class="k">Checks that reused an earlier result</div></div>
</div>
"""
    except Exception:
        return ""


BRIEF_DIR = HOME / ".assistant/brief"
BRIEF_METRICS_PATH = BRIEF_DIR / "brief-metrics.jsonl"


def _brief_trend_svg(width=140, height=30, n=14):
    """Inline-SVG sparkline of decisions_pending_at_brief over the last n
    daily north-star rows. Empty string when fewer than 2 rows exist (or on
    any read problem) — the tile just shows the number alone."""
    try:
        lines = BRIEF_METRICS_PATH.read_text().splitlines()[-n:]
    except Exception:
        return ""
    vals = []
    for line in lines:
        try:
            row = json.loads(line)
        except Exception:
            continue
        v = row.get("decisions_pending_at_brief")
        if isinstance(v, (int, float)):
            vals.append(float(v))
    if len(vals) < 2:
        return ""
    vmax = max(max(vals), 1.0)
    step = (width - 4) / (len(vals) - 1)
    pts = " ".join(
        f"{2 + i * step:.1f},{height - 3 - (v / vmax) * (height - 6):.1f}"
        for i, v in enumerate(vals))
    return (f'<svg class="brief-spark" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}">'
            f'<polyline points="{pts}" fill="none" stroke="currentColor" '
            f'stroke-width="1.5" stroke-linejoin="round"/></svg>')


def _local_hhmm(epoch) -> str:
    try:
        return datetime.fromtimestamp(float(epoch)).strftime("%-I:%M %p")
    except (TypeError, ValueError, OSError, OverflowError):
        return "just now"


def _unpause_hint(ref: str) -> str:
    if mode.is_pro():
        return "Run <code>/attend</code> inside the workspace to remove the pause."
    return (f"To remove the pause, run <code>{e(shlex.join([str(REPO / 'bin/back-off.py'), 'remove', ref]))}</code>.")


def _greeting_for(epoch) -> str:
    """A time-of-day greeting keyed on the brief's build hour (LOCAL, like the
    brief's date key). The brief is a morning artifact, so 'Good morning' is the
    overwhelming case; the fallbacks keep an on-demand afternoon rebuild honest.
    A non-numeric/absent epoch degrades to the neutral morning greeting."""
    try:
        hour = datetime.fromtimestamp(float(epoch)).hour
    except (TypeError, ValueError, OSError, OverflowError):
        return "Good morning"
    if hour < 12:
        return "Good morning"
    if hour < 18:
        return "Good afternoon"
    return "Good evening"


def _pr_topic_key(refs):
    if not isinstance(refs, dict):
        return None
    repo, pr = refs.get("repo"), refs.get("pr")
    if not isinstance(repo, str) or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9_.-]{1,100}", repo):
        return None
    if repo.split("/")[1] in {".", ".."}:
        return None
    if type(pr) is int and pr > 0:
        return repo, pr
    if isinstance(pr, str) and len(pr) <= 20 and re.fullmatch(r"[1-9][0-9]*", pr):
        return repo, int(pr)
    return None


def _review_topics(queue, current):
    """Group exact PR identities; focus.json only orders currently open topics.

    Focus schema: {"topics": [{"repo": "owner/repo", "pr": 123,
    "headline": "...", "recommendation": "...", "evidence_url": "https://...",
    "checked_at": "2026-09-19T16:00:00Z"}]}. Array order sets display order.
    Text stays draft-only. Unmatched entries never create or remove topics.
    New alerts created after checked_at invalidate that topic's pin.
    """
    topics = {}
    for index, row in enumerate(queue):
        key = _pr_topic_key(row.get("refs")) if row.get("source") == "github" else None
        key = key or ("notification", index)
        topics.setdefault(key, {"rows": [], "focus": None})["rows"].append(row)
    if not current:
        return list(topics.values()), ""
    try:
        focus = json.loads((HOME / ".assistant/decisions/focus.json").read_text())
    except FileNotFoundError:
        return list(topics.values()), ""
    except (OSError, ValueError):
        return list(topics.values()), "Focus unavailable; all current topics remain listed."
    if not isinstance(focus, dict) or not isinstance(focus.get("topics"), list):
        return list(topics.values()), "Invalid focus file; all current topics remain listed."
    ordered = []
    invalid = False
    changed = {}
    for entry in focus["topics"]:
        key = _pr_topic_key(entry)
        if not isinstance(entry, dict) or key is None or any(
                not isinstance(entry.get(field), str) or not entry[field].strip()
                for field in ("headline", "recommendation", "evidence_url", "checked_at")):
            invalid = True
            continue
        try:
            url = urlsplit(entry["evidence_url"])
            checked = datetime.fromisoformat(entry["checked_at"].replace("Z", "+00:00"))
            valid = (url.scheme in {"https", "http"} and bool(url.hostname)
                     and not url.username and not url.password and checked.tzinfo is not None
                     and not any(char.isspace() for char in entry["evidence_url"]))
        except ValueError:
            valid = False
        if not valid:
            invalid = True
            continue
        if key in topics and topics[key]["focus"] is None:
            if any(datetime.fromisoformat(row["created_ts"].replace("Z", "+00:00")) > checked
                   for row in topics[key]["rows"]):
                changed[key] = (
                    f"{key[0]} #{key[1]} changed after {entry['checked_at']}; "
                    "dated focus ignored. Review new alerts and recheck the draft.")
                continue
            topics[key]["focus"] = entry
            ordered.append(topics[key])
    ordered.extend(topic for topic in topics.values() if topic["focus"] is None)
    notices = (["Invalid focus entries ignored; all current topics remain listed."]
               if invalid else [])
    notices.extend(note for key, note in changed.items() if topics[key]["focus"] is None)
    return ordered, " ".join(notices)


def render_brief_tab():
    """Render current review topics and the latest brief's supporting sections.

    Original notification controls stay in collapsed history. Receipts, digest,
    health, and the daily trend remain dated snapshots. Returns (html, n_topics).

    The WHOLE body is fenced: any failure (no brief yet, corrupt JSON,
    unexpected shape) degrades to a message div and never breaks the page —
    M0's lesson, same contract as render_fleet_tab."""
    try:
        return _render_brief_tab_inner()
    except Exception as exc:
        return (f'<div class="empty">Brief unavailable — {e(str(exc)[:200])}.'
                f' Rebuild on demand: <code>bin/build-morning-brief.py</code>'
                f'</div>'), 0


def _saved_brief():
    """The newest saved daily brief: (brief, date, notice)."""
    briefs = sorted(BRIEF_DIR.glob("brief-????-??-??.json"))
    if not briefs:
        return {}, "", "No saved summary yet. Completed actions and service details aren't available."
    date_str = briefs[-1].name[len("brief-"):-len(".json")]
    try:
        brief = json.loads(briefs[-1].read_text())
        if not isinstance(brief, dict):
            raise ValueError("not a brief object")
        return brief, date_str, ""
    except (OSError, ValueError):
        return {}, date_str, f"The saved summary from {date_str} couldn't be read. Service details aren't available."


def _render_brief_tab_inner():
    saved, saved_date, snapshot_notice = _saved_brief()
    try:
        brief = brief_store.build_brief()
        live = True
        snapshot_notice = ""
    except Exception:  # noqa: BLE001 — fall back to the saved daily brief
        brief, live = saved, False
    date_str = brief.get("date") or saved_date
    built_at = _local_hhmm(brief.get("epoch")) if live else ""
    current = False
    log_missing = False
    try:
        queue = brief_store.read_current_queue()
        current = True
        queue_notice = (f"Built {built_at} from your current notifications."
                        if live else "This list uses your saved notifications, read when the page was built.")
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        log_missing = isinstance(exc, FileNotFoundError)
        queue = saved.get("queue") or []
        queue_notice = (
            f"Current notifications unavailable ({exc}). "
            + (f"Showing the saved list from {saved_date}; it hasn't been checked for changes."
               if saved else "No saved notification list is available."))
    topics, focus_notice = _review_topics(queue, current)
    counts_available = current or "queue" in saved
    topic_count = len(topics) if counts_available else "?"
    alert_count = len(queue) if counts_available else "?"
    github_topics = sum(
        topic["rows"][0].get("source") == "github"
        and _pr_topic_key(topic["rows"][0].get("refs")) is not None
        for topic in topics)
    other_topics = len(topics) - github_topics
    sources = []
    if github_topics:
        sources.append(f"{github_topics} GitHub pull requests")
    if other_topics:
        sources.append(f"{other_topics} other notification groups")
    source_label = " · ".join(sources) or "No notification groups"
    count_label = (f"{source_label} · {alert_count} raw alerts"
                   if counts_available else "Notification counts unavailable")
    brief_off = not mode.job_settings()["brief"]
    brief_off_html = brief_off_notice() if brief_off else ""
    brief = {**brief, "queue": queue,
             "counts": {**(brief.get("counts") or {}), "open_decisions": len(queue)}}
    receipts = brief.get("handled_overnight") or []
    digest = brief.get("digest") or {}
    health = brief.get("health") or {}
    interrupts = health.get("interrupts") or {}

    # Saved narration belongs to the dated snapshot, not the current log.
    narrator = None
    narrative = {"summary": "", "recommendations": {}, "source": "template"}
    try:
        if str(REPO / "src") not in sys.path:
            sys.path.insert(0, str(REPO / "src"))
        from assistant import narrator as narrator  # noqa: PLC0415
        if not current:
            narrative = narrator.narrative_for_brief(brief)
    except Exception:  # noqa: BLE001 — no voice is fine; the floor still renders
        narrator = None
    recs = narrative.get("recommendations") or {}

    def _rec_for(d):
        rid = d.get("id") or ""
        if rid in recs and isinstance(recs[rid], str):
            return recs[rid]
        if narrator is not None:
            return narrator.deterministic_recommendation(d)
        label = d.get("default_label") or "Accept"
        when = {"now": "today", "high": "today"}.get(
            d.get("urgency") or "", "when you get to it")
        return f"{label} — {when}."

    def _urgency_badge(d):
        lane = d.get("lane")
        urg = d.get("urgency")
        if lane == "escalate" or urg == "now":
            return "u1", "today"
        if urg == "high":
            return "u2", "today"
        return "u3", "this week"

    # ─── stats strip + north-star trend ───
    spark = _brief_trend_svg()
    trend_tile = (
        f'<div class="stat brief-trend"><div class="v">{alert_count}'
        f'{spark}</div>'
        f'<div class="k">Individual alerts · daily totals</div></div>')
    # Nothing expires for going unseen while the brief is off.
    unseen_tile = "" if brief_off else (
        f'<div class="stat"><div class="v">{int(health.get("expired_unseen_24h") or 0)}</div>'
        '<div class="k">Expired unseen · 24h</div></div>')
    stats = f"""
<div class="stats">
  <div class="stat"><div class="v">{topic_count}</div><div class="k">Notification groups · not workspaces</div></div>
  {trend_tile}
  <div class="stat"><div class="v">{len(receipts)}</div><div class="k">Handled overnight</div></div>
  <div class="stat"><div class="v">{sum(len(v) for v in digest.values())}</div><div class="k">FYI digest rows</div></div>
  <div class="stat"><div class="v">{int(interrupts.get('delivered_24h') or 0)} / {int(interrupts.get('denied_24h') or 0)}</div><div class="k">Interrupts delivered / denied</div></div>
  {unseen_tile}
</div>"""

    # ─── 1. decision queue ───
    HISTORY_CHUNK_SIZE = 40
    if queue:
        alert_html = {}
        history_rows = [row for topic in topics for row in topic["rows"]]
        for rank, d in enumerate(history_rows, start=1):
            dec_id = d.get("id") or ""
            lane = (d.get("lane") or "?")
            lane_cls = {"escalate": "lane-escalate", "staged": "lane-staged",
                        "digest": "lane-digest"}.get(lane, "")
            prov = d.get("policy_id") or "triage"
            urg_cls, urg_label = _urgency_badge(d)
            triage_info = d.get("triage") or {}
            triage_html = ""
            if triage_info.get("suggested_lane"):
                triage_html = (f'<div class="alts">triage suggests '
                               f'<code>{e(str(triage_info["suggested_lane"]))}</code>'
                               f' — {e(str(triage_info.get("rationale") or "")[:160])}</div>')
            ws_ref = d.get("ws_ref")
            ws_btn = (f'<button class="btn" data-ws="{e(ws_ref)}" '
                      f'onclick="openWs(this)">Open {e(ws_ref)}</button>'
                      if ws_ref else "")
            # Strategist-prepared decision context (Keel M6 pre-research), inline
            # when present. LLM output over attacker-controllable connector text,
            # so it MUST be e()-escaped (M3's XSS lesson) — a <script> renders as
            # inert text. The narrator's per-decision recommendation (below) is
            # the one-line editorial take; this is the fuller research context.
            strat_ctx = d.get("strategist_context")
            strat_html = (f'<div class="strat-ctx"><span class="strat-ctx-h">'
                          f'Background information</span>{e(str(strat_ctx))}</div>'
                          if strat_ctx else "")
            # The recommendation is narrator prose (or a deterministic template)
            # — same escaping contract as the strategist context.
            rec_html = (f'<div class="drec">{e(str(_rec_for(d)))}</div>')
            alert_html[id(d)] = f"""
<div class="drow brief-dec {lane_cls}" data-dec-row="{e(dec_id)}">
  <span class="dn">{rank}</span>
  <div class="dbody">
    <div class="dtitle">{e(d.get('title') or dec_id)}</div>
    <div class="dmeta">{e(lane)} · via {e(str(prov))} · score {float(d.get('score') or 0):.0f} · {float(d.get('age_h') or 0):.1f}h old</div>
    <div class="ddesc">{e(d.get('snippet') or '')}</div>
    {strat_html}
    {triage_html}
    {rec_html}
    <div class="dbtns">
      <button class="btn dec-act" data-dec="{e(dec_id)}" data-action="accept">{e(d.get('default_label') or 'Accept')}</button>
      <button class="btn dec-act" data-dec="{e(dec_id)}" data-action="snooze" data-minutes="60">Snooze 1h</button>
      <button class="btn dec-act" data-dec="{e(dec_id)}" data-action="reject">Reject</button>
      <button class="btn dec-act" data-dec="{e(dec_id)}" data-action="wrong_lane" title="Reject AND file a policy proposal to re-lane this (source, kind)">Wrong lane</button>
      {ws_btn}
    </div>
  </div>
  <span class="urg {urg_cls}">{e(urg_label)}</span>
</div>"""
        cards = []
        for topic in topics:
            alerts, focus = topic["rows"], topic["focus"]
            first = alerts[0]
            key = _pr_topic_key(first.get("refs")) if first.get("source") == "github" else None
            identity = f"{key[0]} #{key[1]}" if key else str(first.get("source") or "notification")
            context_key = f"brief-pr:{key[0]}:{key[1]}" if key else f"brief-alert:{first['id']}"
            headline = focus["headline"] if focus else first.get("title") or first["id"]
            focus_html = (
                f'<p class="drec">Suggested next step: {e(focus["recommendation"])}</p>'
                f'<p class="dmeta">Checked at {e(focus["checked_at"])} · '
                f'<a href="{e(focus["evidence_url"])}" target="_blank" rel="noopener noreferrer">'
                f'Evidence</a></p>' if focus else "")
            history = "".join(alert_html[id(row)] for row in alerts[:HISTORY_CHUNK_SIZE])
            for start in range(HISTORY_CHUNK_SIZE, len(alerts), HISTORY_CHUNK_SIZE):
                end = min(start + HISTORY_CHUNK_SIZE, len(alerts))
                history += (
                    f'<details class="notification-chunk" '
                    f'data-context-key="{e(context_key)}:alerts:{start}">'
                    f'<summary>Alerts {start + 1}-{end} of {len(alerts)}</summary>'
                    + "".join(alert_html[id(row)] for row in alerts[start:end])
                    + '</details>')
            cards.append(
                f'<article class="review-topic"><h3>{e(str(headline))}</h3>'
                f'<p class="dmeta">{e(identity)} · {len(alerts)} raw alerts</p>{focus_html}'
                f'<details class="notification-history" data-context-key="{e(context_key)}">'
                f'<summary>Notification history and controls '
                f'({len(alerts)} raw alerts)</summary>'
                + history + '</details></article>')
        queue_html = "".join(cards[:3])
        if len(cards) > 3:
            queue_html += (
                f'<details class="more-review-topics" data-context-key="brief-more-topics">'
                f'<summary>{len(cards) - 3} more notification groups'
                f'</summary>{"".join(cards[3:])}</details>')
    else:
        queue_html = ('<div class="empty">No open notifications in the current log.</div>'
                      if current else '<div class="empty">The current list is unavailable, so its count is unknown.</div>')
    if not mode.job_settings()["decisions"]:
        # With decisions off the log may never have been created; say so
        # instead of calling a log that was never written unavailable.
        notice = decisions_off_notice(bool(queue))
        queue_html = notice if not queue and (current or log_missing) else notice + queue_html

    # ─── 2. handled overnight ───
    if receipts:
        rrows = []
        for r in receipts[:40]:
            meta_bits = [b for b in (r.get('kind') or '',
                                     r.get('ws_ref') or '',
                                     (r.get('ts') or '')[11:19]) if b]
            rrows.append(f"""
<div class="rrow">
  <span class="rmark">✓</span>
  <div>
    <div class="rtitle">{e(r.get('evidence') or r.get('key') or '')}</div>
    <div class="rev">{e(' · '.join(meta_bits))}</div>
  </div>
</div>""")
        receipts_html = f'<div class="feed">{"".join(rrows)}</div>'
    else:
        receipts_html = '<div class="empty">No automatic actions are recorded in the last 24 hours.</div>'

    # ─── 3. FYI digest (grouped by source, collapsed) ───
    if digest:
        groups = []
        for src, items in digest.items():
            lis = "".join(
                f'<div class="row"><span class="ts">{e((it.get("ts") or "")[11:19])}</span>'
                f'<span class="pill scope">{e(it.get("kind") or "")}</span>'
                f'<span class="action-text">{e(it.get("title") or "")}</span>'
                f'<span class="outcome">{e(it.get("policy_id") or "")}</span></div>'
                for it in items)
            groups.append(
                f'<details class="digest-group"><summary>{e(src)} '
                f'<span class="count">{len(items)}</span></summary>'
                f'<div class="feed">{lis}</div></details>')
        digest_html = "".join(groups)
    else:
        digest_html = '<div class="empty">No FYI items in the last 24h.</div>'

    # ─── 4. health ───
    chips = []
    for src, info in sorted((health.get("event_sources") or {}).items()):
        age = info.get("latest_age_sec")
        if age is None:
            cls, label = "cold", "never"
        elif age < 3600:
            cls, label = "fresh", age_str(age)
        elif age < 6 * 3600:
            cls, label = "warm", age_str(age)
        else:
            cls, label = "cold", age_str(age)
        chips.append(f'<span class="ws-live-age {cls}" '
                     f'title="{int(info.get("count_24h") or 0)} events · 24h">'
                     f'{e(src)} · {e(label)}</span>')
    for name, hb in sorted((health.get("connectors") or {}).items()):
        # A dead connector (stale last_poll) or an expired OAuth token shows
        # cold + a reason; a healthy one shows fresh. The verdict is computed
        # in brief.py; the renderer only colors it (design M5: visible within
        # one morning). A not_configured (opted-out) connector is DELIBERATELY
        # omitted from the health chips — an optional connector nobody set up is
        # not a health signal; it lives in the Connections panel as "available".
        if hb.get("status") == "not_configured":
            continue
        stale = bool(hb.get("stale"))
        token_expired = bool(hb.get("token_expired"))
        if token_expired:
            cls, tail = "cold", "token expired"
        elif stale:
            cls, tail = "cold", "stale"
        elif hb.get("status") == "error" or not hb.get("ok", True):
            # F2: a connector that ERRORS every poll refreshes last_poll on each
            # failed poll, so it is never "stale" — but classify_connector (the
            # single source of truth) already marked it error/ok:false. Alarm on
            # THAT, else an errored-but-polling connector reads "fresh" forever
            # and never surfaces as needing attention.
            errs = hb.get("errors") or []
            tail = "error"
            if errs:
                tail = "error · " + "; ".join(str(x) for x in errs[:2])
            cls = "cold"
        else:
            cls, tail = "fresh", str(hb.get("last_poll") or "?")
        title = f"connector heartbeat · {name}"
        if hb.get("token_expiry"):
            title += f" · token_expiry {hb.get('token_expiry')}"
        chips.append(f'<span class="ws-live-age {cls}" '
                     f'title="{e(title)}">{e(name)} · {e(tail)}</span>')
    q_pending = health.get("quarantine_pending")
    if q_pending:
        chips.append(f'<span class="ws-live-age cold">quarantine · {int(q_pending)}</span>')
    # Frontier shadow-audit (Keel M8): the Opus-vs-Sonnet Observer agreement over
    # the last 24h. A high agree-rate is the "judgment is NOT drifting" proof; a
    # low one is the alarm. The tooltip carries the specific disagreements so the
    # divergence is inspectable, not just a number.
    audit = health.get("observer_audit") or {}
    if audit.get("available"):
        if audit.get("failing"):
            # Attempts landing zero comparisons — a dead audit (e.g. a rejected
            # frontier model id). Surface it LOUD so it can't read as agreement.
            le = audit.get("last_error") or "frontier produced no verdicts"
            fails = int(audit.get("failed_attempts") or 0)
            chips.append(
                f'<span class="ws-live-age cold" title="frontier audit FAILING · '
                f'{e(str(le))}">frontier audit · FAILING ({fails} fail · 24h)</span>')
        else:
            rate = audit.get("agree_rate")
            dis = int(audit.get("disagreements") or 0)
            compared = int(audit.get("compared") or 0)
            agreed = int(audit.get("agreed") or 0)
            if isinstance(rate, (int, float)):
                acls = "fresh" if rate >= 0.9 else ("warm" if rate >= 0.75 else "cold")
                pct = f"{rate * 100:.0f}%"
            else:
                acls, pct = "fresh", "n/a"
            recent = audit.get("recent_diffs") or []
            tip = "; ".join(
                f"{d.get('ws_ref')}: sonnet={d.get('sonnet')} vs frontier={d.get('frontier')}"
                for d in recent[:5]) or "no disagreements in the last 24h"
            chips.append(
                f'<span class="ws-live-age {acls}" title="frontier audit · {e(tip)}">'
                f'frontier audit · {agreed}/{compared} agree ({e(pct)}) · '
                f'{dis} diff · 24h</span>')
    # Provider health (Factory bulletproofing A5): an opted-in droid that goes
    # dark books status=failed cost rows every pulse. Surface a FAILING provider
    # LOUD so the fleet never reads green while its LLM driver is blind.
    for prov, ph in sorted((health.get("providers") or {}).items()):
        if not isinstance(ph, dict):
            continue
        calls = int(ph.get("calls") or 0)
        failed = int(ph.get("failed") or 0)
        if ph.get("failing"):
            lc = ph.get("last_failed_caller") or "?"
            chips.append(
                f'<span class="ws-live-age cold" title="provider {e(str(prov))} '
                f'FAILING · {failed}/{calls} calls failed (24h) · last: {e(str(lc))}">'
                f'{e(str(prov))} · FAILING ({failed}/{calls} · 24h)</span>')
        elif failed:
            chips.append(
                f'<span class="ws-live-age warm" title="provider {e(str(prov))} · '
                f'{failed}/{calls} calls failed (24h)">'
                f'{e(str(prov))} · {failed}/{calls} fail · 24h</span>')
    health_html = (
        f'<div class="brief-health-chips">{"".join(chips)}</div>'
        if chips else
        '<div class="empty">No event-source health data (world.json has no events section yet).</div>')

    budget = interrupts.get("budget") or {}
    budget_note = (
        f'<div class="meta" style="margin-top:8px;">noise budget: '
        f'page {int(budget.get("page") or 0)}/day · '
        f'notify {int(budget.get("notify") or 0)}/day — denials are ledgered, '
        f'silence is verified, not assumed</div>')

    seen = (BRIEF_DIR / f"brief-{saved_date}.seen.json").exists()
    seen_note = "seen" if seen else "unseen — viewing this tab records it"
    if brief_off:
        seen_note = "No copy is saved each morning"

    # ─── editorial header: eyebrow · good morning · voice summary ───
    summary_txt = (f"{count_label}. "
                   "These are alerts, not open workspaces or confirmed decisions.")
    voice_tag = '<span class="voice-tag">notification summary</span>'
    summary_html = (
        f'<p class="brief-summary template-voice">{e(summary_txt)}{voice_tag}</p>')
    eyebrow = f"Brief · built {built_at}" if built_at else f"Brief · saved {date_str}"
    if brief_off:
        eyebrow = (f"Live summary · updated {built_at}" if built_at
                   else f"Last saved brief · {date_str}" if date_str else "Live summary unavailable")
    header_html = (
        f'<div class="brief-eyebrow">{e(eyebrow)}</div>'
        '<h1 class="brief-hello">Notifications, separate from your sessions</h1>'
        f'{summary_html}')

    # With the brief off, viewing the tab records nothing, so the page doesn't
    # send the "seen" signal.
    footer_label = "Built" if live else "Summary saved"
    if brief_off:
        footer_label = "Live summary built" if live else "Last saved brief from"
    stamp = brief.get("ts") or "?"
    if brief_off and not live and not brief.get("ts"):
        footer_label, stamp = "Live summary unavailable", ""
    date_attribute = f' data-brief-date="{e(saved_date)}"' if saved and not brief_off else ""
    html = f"""
<div class="brief-root"{date_attribute}>
{header_html}
<p class="meta">GitHub alerts can include closed pull requests with follow-ups. They do not add sessions to your workload.</p>
<button class="btn" id="brief-refresh" onclick="briefRefresh()">Refresh now</button>
<button class="btn" onclick="showTab('overview')">Back to sessions</button>
<p class="snapshot-status" data-current-queue="{str(current).lower()}">{e(queue_notice)}</p>
<p class="meta">{e(snapshot_notice)} {e(focus_notice)}</p>
{brief_off_html}
{stats}

<div class="section">
  <h2>Notification groups <span class="count">{e(count_label)}</span></h2>
  {queue_html}
</div>

<div class="section">
  <h2>Completed actions <span class="count">{len(receipts)} · handled overnight</span></h2>
  {receipts_html}
</div>

<div class="section">
  <h2>Other updates <span class="count">{sum(len(v) for v in digest.values())} · grouped by source</span></h2>
  {digest_html}
</div>

<div class="section">
  <h2>Service status <span class="count">things to check</span></h2>
  {health_html}
  {budget_note}
</div>

<div class="brief-footer">{e((footer_label + " " + stamp).strip())}. {e(seen_note)}.</div>
<details class="brief-footer"><summary>Technical details</summary>
<p>The brief rebuilds every time the page updates. To save today's copy, run <code>python3 bin/build-morning-brief.py</code>.</p>
</details>
</div>
"""
    return html, len(topics)


def render_decisions_tab(world):
    triage = load_assistant_state()
    awaiting_html, awaiting_n = render_awaiting(world, state=triage)
    activity_html, activity_n = render_activity(world)
    live_html, live_n = render_live_sessions(world)
    counts = world.get("counts", {})
    actions_24h = len(triage.get("actions_taken") or [])
    gen = _overview_timestamp(_assistant_generated_at(triage))
    fresh = _overview_fresh(gen, utc_now().timestamp())
    triage_age = "?"
    if gen is not None:
        triage_age = age_str(utc_now().timestamp() - gen)
    request_label = "Awaiting input" if fresh else "Saved requests"
    request_count = awaiting_n if fresh else "Unverified"
    request_heading = (
        f'Awaiting your input <span class="count">{awaiting_n}</span>'
        if fresh else "Saved requests")
    metering_html = render_metering_stats()
    return f"""
<div class="stats">
  <div class="stat" id="requests-stat"><div class="v">{request_count}</div><div class="k">{request_label}</div></div>
  <div class="stat"><div class="v">{actions_24h}</div><div class="k">Assistant actions</div></div>
  <div class="stat"><div class="v">{counts.get('truly_active_30m', 0)}</div><div class="k">Active sessions</div></div>
  <div class="stat"><div class="v">{counts.get('human_sessions', 0)}</div><div class="k">Live · {counts.get('cron_sessions', 0)} cron hidden</div></div>
  <div class="stat"><div class="v">{triage_age}</div><div class="k">Last Assistant pulse</div></div>
</div>
{metering_html}

<div class="section" id="assistant-requests" data-generated-at="{gen or ''}">
  <h2 id="requests-heading">{request_heading}</h2>
  {awaiting_html}
</div>

<div class="section">
  <h2>Open sessions <span class="count">{live_n} active</span></h2>
  {live_html}
</div>

<div class="section">
  <h2>Decisions <span class="count">{activity_n} · last {ACTIVITY_HOURS}h</span></h2>
  {activity_html}
</div>
""", awaiting_n if fresh else None


def last_activity(transcript_path: str | None, max_chars: int = 200) -> str | None:
    """Return the most recent assistant TEXT turn from the transcript.
    Skips tool_use blocks entirely — the user cares what the agent is
    SAYING, not which tool it's invoking. None if no transcript or no
    text turn found.

    Reads only the tail (~32KB) — agents can emit many tool_uses between
    text turns. Copilot can log hundreds of KB of model events after its last
    reply, so its tail is ~256KB, then ~4MB when that holds no reply."""
    if not transcript_path or not os.path.exists(transcript_path):
        return None
    copilot = agent_session.agent_from_transcript(transcript_path) == agent_session.COPILOT
    for window in ((262144, 4194304) if copilot else (32768,)):
        try:
            size = os.path.getsize(transcript_path)
            with open(transcript_path, "rb") as f:
                f.seek(max(0, size - window))
                tail = f.read().decode("utf-8", errors="replace")
        except Exception:
            return None
        text = _last_assistant_text(tail, max_chars)
        if text or size <= window:
            return text
    return None


def _last_assistant_text(tail: str, max_chars: int) -> str | None:
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if agent_session.record_role(d) != "assistant":
            continue
        content = agent_session.record_content(d) or []
        if isinstance(content, str):
            text = " ".join(content.split()).strip()
            if text:
                return (text[:max_chars - 1] + "…"
                        if len(text) > max_chars else text)
        if not isinstance(content, list):
            continue
        for c in reversed(content):
            if not isinstance(c, dict):
                continue
            if c.get("type") != "text":
                continue
            text = (c.get("text", "") or "").strip()
            if not text:
                continue
            text = " ".join(text.split())  # collapse whitespace
            if len(text) > max_chars:
                text = text[:max_chars - 1] + "…"
            return text
    return None


def session_agent_status(sess: dict | None) -> str | None:
    """"working" when the last assistant turn was a tool_use or a tool call
    is still in flight (Copilot's tool requests carry no text), "idle"
    otherwise, None with no session."""
    if not sess:
        return None
    text = (sess.get("last_assistant") or {}).get("text", "") or ""
    return "working" if text.startswith("[tool_use:") or sess.get("pending_tool_use") is True else "idle"


def render_workspaces_tab():
    """Read ~/.assistant/observer-summaries/<ws>.json (one file per workspace,
    written each pulse by the Assistant) and render a row per workspace with
    its current summary + verdict.

    Filtered to workspaces currently open in cmux (via world.json snapshot).
    Stale summaries for closed workspaces are skipped. The summary is
    written by the Observer and saved at end-of-pulse — no extra LLM calls
    happen here."""
    summaries_dir = HOME / ".assistant/observer-summaries"
    if not summaries_dir.exists():
        return no_workspace_summaries(), 0

    # Read the back-off list — those workspaces should NOT appear as rows
    # in the Workspaces tab (the Assistant ignores them, so the dashboard
    # row is misleading: stale verdict + stale "NEXT" we'll never act on).
    back_off_path = HOME / ".assistant/back-off.json"
    backed_off: dict[str, dict] = {}
    if back_off_path.exists():
        try:
            for w in (json.loads(back_off_path.read_text()).get("workspaces") or []):
                ref = w.get("ws_ref")
                if ref:
                    backed_off[ref] = {
                        "reason": w.get("reason", ""),
                        "added_ts": w.get("added_ts", 0),
                    }
        except Exception:
            pass

    # Pull live signals from world.json: open workspaces + per-workspace
    # last_turn_age_sec / agent_status / cwd / pr_refs.
    open_ws: set[str] = set()
    ws_meta: dict[str, dict] = {}
    try:
        world_data = json.loads(WORLD_PATH.read_text())
        for w in world_data.get("workspaces", []) or []:
            ref = w.get("ws_ref") or w.get("ref") or w.get("workspace_ref")
            if ref and ref not in backed_off:
                open_ws.add(ref)
                ws_meta[ref] = w

        # Index live_sessions by tab_id so we can correlate workspace → session.
        sess_by_tab: dict[str, dict] = {}
        for s in world_data.get("live_sessions", []) or []:
            tab = s.get("tab_id")
            if tab:
                sess_by_tab[tab] = s
        # Stitch session signals into workspace meta.
        for ref, w in ws_meta.items():
            for surf in (w.get("surfaces") or []):
                # In cmux, surface.ref maps to a tab_id elsewhere; we only
                # have ref on surfaces. The ws_meta panel_id mapping isn't
                # exposed here. Best we can do: match by cwd of any session
                # whose tab_id appears in panel_ids — fall back to None.
                pass
            # Look up session by matching cwd: world.live_sessions has a cwd
            # field; ws_meta doesn't carry cwd directly — but the summary file
            # for this workspace does. We attach session info per-row below.
    except Exception:
        world_data = {}

    def session_for_ws(ws_cwd: str) -> dict | None:
        """Find live_sessions entry whose cwd matches the workspace cwd. Best-effort."""
        if not ws_cwd:
            return None
        for s in world_data.get("live_sessions", []) or []:
            if s.get("cwd") == ws_cwd:
                return s
        return None

    rows = []
    now = utc_now().timestamp()
    for jf in sorted(summaries_dir.glob("*.json")):
        try:
            data = json.loads(jf.read_text())
        except Exception:
            continue
        ws_ref = data.get("ws_ref") or jf.stem
        if open_ws and ws_ref not in open_ws:
            continue
        title = data.get("title") or ""
        cwd = data.get("cwd") or ""

        # Verdict: new schema field. Fall back to legacy `classification`.
        verdict = data.get("verdict")
        if not verdict:
            classification = (data.get("classification") or "").upper()
            verdict = {
                "ACTIVE":        "active",
                "DONE":          "ready_for_cleanup",
                "STRANDED":      "stranded",
                "AWAITING_USER": "needs_user",
                "BROKEN":        "needs_user",
                "UNKNOWN":       "unknown",
            }.get(classification, "unknown")

        summary = data.get("summary") or data.get("summary_for_next_pulse") or "(no summary recorded yet)"
        next_step = data.get("next") or ""
        ts = data.get("ts") or data.get("last_updated_ts") or 0
        age_sec = max(0, int(now - ts)) if ts else None

        # Live signals from the workspace's session (if found).
        sess = session_for_ws(cwd)
        last_turn_age = sess.get("last_turn_age_sec") if sess else None
        agent_status = session_agent_status(sess)

        pr_refs = data.get("pr_refs") or []

        # NOW line — most recent assistant text turn from transcript.
        now_text = None
        if sess and sess.get("transcript_path"):
            now_text = last_activity(sess["transcript_path"])

        rows.append({
            "ws_ref": ws_ref, "title": title, "cwd": cwd, "verdict": verdict,
            "summary": summary, "next": next_step, "age_sec": age_sec, "ts": ts,
            "agent_status": agent_status, "last_turn_age_sec": last_turn_age,
            "pr_refs": pr_refs, "now_text": now_text,
        })

    rows.sort(key=lambda r: -(r.get("ts") or 0))

    if not rows:
        return no_workspace_summaries(), 0

    def fmt_age(s):
        if s is None:
            return "—"
        if s < 60:
            return f"{s}s"
        if s < 3600:
            return f"{s // 60}m"
        return f"{s // 3600}h"

    # Title-prefix → category tag (gives every row a contextual chip).
    def category_tag(title: str) -> tuple[str, str] | None:
        t = (title or "")
        if t.startswith("Auto:"):       return ("auto",     "category-auto")
        if t.startswith("Resumed:"):    return ("resumed",  "category-resumed")
        if "deflake" in t.lower():      return ("deflake",  "category-deflake")
        if "audit" in t.lower():        return ("audit",    "category-audit")
        if "phonebook" in t.lower():    return ("phonebook","category-audit")
        if "Architect" in t:            return ("arch",     "category-arch")
        if "Assistant" in t:            return ("internal", "category-internal")
        if "probe" in t.lower():        return ("probe",    "category-internal")
        if "combine" in t.lower():      return ("combine",  "category-arch")
        return None

    # icon · short label · CSS class suffix (drives tinted bg + glow)
    VERDICT_PILL = {
        "active":            ('▶', 'active',   'active'),
        "ready_for_merge":   ('✓', 'merge',    'merge'),
        "ready_for_cleanup": ('✦', 'cleanup',  'cleanup'),
        "stranded":          ('⚠', 'stranded', 'stranded'),
        "needs_user":        ('ⓘ', 'user',     'user'),
        "unknown":           ('—', 'unknown',  'unknown'),
    }

    html_rows = []
    for r in rows:
        icon, label, vcls = VERDICT_PILL.get(r["verdict"], VERDICT_PILL["unknown"])
        stale = (r["age_sec"] or 0) > 300
        age_class = " stale" if stale else ""

        # Status dot: green pulse when working, dim circle when idle, hollow if unknown.
        if r["agent_status"] == "working":
            status_dot = '<span class="status-dot working" title="Agent working — tool_use in flight"></span>'
        elif r["agent_status"] == "idle":
            status_dot = '<span class="status-dot idle" title="Agent idle"></span>'
        else:
            status_dot = '<span class="status-dot unknown" title="No live session detected"></span>'

        # Category chip
        cat = category_tag(r["title"])
        cat_chip = f'<span class="ws-cat {cat[1]}">{cat[0]}</span>' if cat else ''

        # PR chips — small monospace pills.
        pr_chips = ""
        if r["pr_refs"]:
            chips = "".join(
                f'<span class="ws-pr-chip">PR #{p}</span>'
                for p in r["pr_refs"][:3]
            )
            pr_chips = f'<span class="ws-pr-chips">{chips}</span>'

        # Last-turn age chip — separate from summary-age. Only show if known.
        live_age_chip = ""
        if r["last_turn_age_sec"] is not None:
            la = r["last_turn_age_sec"]
            la_str = fmt_age(la)
            la_class = "fresh" if la < 600 else ("warm" if la < 1800 else "cold")
            live_age_chip = f'<span class="ws-live-age {la_class}" title="Last turn {la_str} ago">⟳ {la_str}</span>'

        # NOW line — agent's most recent narrative text.
        if r["now_text"]:
            now_html = (
                f'<div class="ws-now now-text">'
                f'<span class="ws-now-label">NOW</span>'
                f'<span class="ws-now-text">{e(r["now_text"])}</span>'
                f'</div>'
            )
        else:
            now_html = (
                '<div class="ws-now now-empty">'
                '<span class="ws-now-label">NOW</span>'
                '<span class="ws-now-text">no recent narrative</span>'
                '</div>'
            )

        # NEXT line — Observer's prediction of the next step.
        if r["next"]:
            next_html = (
                f'<div class="ws-next">'
                f'<span class="ws-next-label">NEXT</span>'
                f'<span class="ws-next-text">{e(r["next"])}</span>'
                f'</div>'
            )
        else:
            next_html = (
                '<div class="ws-next next-empty">'
                '<span class="ws-next-label">NEXT</span>'
                '<span class="ws-next-text">unknown</span>'
                '</div>'
            )

        html_rows.append(
            f'<div class="ws-row verdict-{vcls}-row">'
            f'  <div class="ws-row-head">'
            f'    {status_dot}'
            f'    <button class="ws-ref-btn" data-ws="{e(r["ws_ref"])}" onclick="openWs(this)" title="Focus this workspace in cmux">{e(r["ws_ref"])}</button>'
            f'    <span class="ws-title">{e(r["title"])}</span>'
            f'    {cat_chip}'
            f'    {pr_chips}'
            f'    {live_age_chip}'
            f'    <span class="verdict-pill verdict-{vcls}"><span class="vp-icon">{icon}</span>{e(label)}</span>'
            f'    <span class="ws-age{age_class}" title="Summary written {fmt_age(r["age_sec"])} ago">{fmt_age(r["age_sec"])}</span>'
            f'  </div>'
            f'  {now_html}'
            f'  {next_html}'
            f'  <div class="ws-summary">{e(r["summary"])}</div>'
            f'</div>'
        )

    # Backed-off workspaces — show a card per ws with the signals the user
    # most likely wants while deciding whether to /attend: title (so you
    # can tell which work you parked), agent's last-turn age (still
    # working?), open PR refs, when you backed it off, and the reason.
    # Pulled from world.json (live cmux state) joined with the most recent
    # observer summary on disk and the back-off list itself.
    backoff_html = ""
    if backed_off:
        # Re-fetch session signals for backed-off workspaces too. We
        # filtered them out of `open_ws` and `ws_meta` earlier; rebuild
        # a tiny meta map just for the banner.
        bo_meta: dict[str, dict] = {}
        try:
            for w in world_data.get("workspaces", []) or []:
                ref = w.get("ws_ref") or w.get("ref") or w.get("workspace_ref")
                if ref and ref in backed_off:
                    bo_meta[ref] = w
        except Exception:
            pass

        cards = []
        now_ts = utc_now().timestamp()
        for ref in sorted(backed_off.keys()):
            entry = backed_off[ref]
            world_w = bo_meta.get(ref) or {}
            title = world_w.get("title") or ""

            # Most-recent observer summary (might be stale — that's fine,
            # it's still the last thing we knew about the ws).
            summ_path = summaries_dir / f"{ref.replace(':', '_')}.json"
            sess = None
            pr_refs = []
            if summ_path.exists():
                try:
                    sd = json.loads(summ_path.read_text())
                    pr_refs = sd.get("pr_refs") or []
                    cwd_for_sess = sd.get("cwd") or ""
                    if cwd_for_sess:
                        sess = session_for_ws(cwd_for_sess)
                except Exception:
                    pass

            # Last-turn age (best effort)
            la_chip = ""
            if sess and sess.get("last_turn_age_sec") is not None:
                la = sess["last_turn_age_sec"]
                la_str = fmt_age(la)
                la_class = "fresh" if la < 600 else ("warm" if la < 1800 else "cold")
                la_chip = f'<span class="ws-live-age {la_class}" title="Last turn {la_str} ago">⟳ {la_str}</span>'

            pr_chips = ""
            if pr_refs:
                chips = "".join(f'<span class="ws-pr-chip">PR #{p}</span>' for p in pr_refs[:3])
                pr_chips = f'<span class="ws-pr-chips">{chips}</span>'

            # When backed off
            added_ts = int(entry.get("added_ts") or 0)
            since_chip = ""
            if added_ts:
                since = max(0, int(now_ts - added_ts))
                since_chip = f'<span class="backoff-since" title="Backed off {fmt_age(since)} ago">backed off {fmt_age(since)} ago</span>'

            reason = entry.get("reason") or ""
            cards.append(
                f'<div class="backoff-card">'
                f'  <div class="backoff-card-head">'
                f'    <button class="ws-ref-btn" data-ws="{e(ref)}" onclick="openWs(this)" title="Focus this workspace in cmux">{e(ref)}</button>'
                f'    <span class="ws-title">{e(title)}</span>'
                f'    {pr_chips}'
                f'    {la_chip}'
                f'    {since_chip}'
                f'  </div>'
                f'  <div class="backoff-card-reason">{e(reason)}</div>'
                f'  <div class="backoff-hint">{_unpause_hint(ref)}</div>'
                f'</div>'
            )

        backoff_html = (
            f'<div class="backoff-section">'
            f'  <div class="backoff-section-head">'
            f'    <span class="backoff-label">Backed off · {len(backed_off)}</span>'
            f'  </div>'
            f'  {"".join(cards)}'
            f'</div>'
        )

    return f'{backoff_html}<div class="ws-list">{"".join(html_rows)}</div>', len(rows)


# Pro mode's "Why?" on a task card. Its style and script travel inside the Tasks tab's own content, never in the page's
# head, because the page's refresh swaps that content and nothing else: a page loaded in default mode and then switched
# to Pro gets the cards, and so gets these too. A `<style>` in swapped content applies; a `<script>` doesn't run, so the
# source is kept in an inert element and each button's own `onclick` (which does run) puts it on the page the first time
# one is selected. The head of the page is the same in both modes.
WHY_ONCLICK = ("if(!window.whyToggle){const s=document.createElement('script');"
               "s.textContent=document.getElementById('why-source').textContent;document.head.append(s)}"
               "whyToggle(this)")
# The panel is a `details` so the page's own refresh already leaves it open (it skips
# the swap while one is open, and reopens the ones that were open after a swap); the button opens and closes it.
WHY_PANEL = ('<details class="todo-why" data-id="{id}" data-context-key="why-{id}"><summary>Why?</summary>'
             '<div class="why-body" role="region" aria-label="What Assistant did with this task"></div></details>')
WHY_CSS = """
.row.todo-row .todo-why { margin-top: 8px; }
.row.todo-row .todo-why:not([open]) { display: none; }
.row.todo-row .todo-why > summary { display: none; }
.todo-why .why-body { padding: 8px 10px; border: 1px solid var(--line-strong); border-radius: 8px; font: 13px/1.5 var(--sans); color: var(--text-2); }
.todo-why .why-body p { margin: 0 0 6px; }
.todo-why .why-steps { margin: 0 0 6px; padding: 0; list-style: none; }
.todo-why .why-steps li { display: flex; gap: 10px; padding: 2px 0; }
.todo-why .why-steps time { flex: none; width: 9.5em; font: 11px/18px var(--mono); color: var(--muted); }
.todo-why .why-steps li[data-kind="now"] { margin-top: 4px; padding-top: 6px; border-top: 1px solid var(--line); color: var(--text); }
.todo-why .why-foot { font: 11px/16px var(--mono); color: var(--muted); }
@media (max-width: 620px) { .todo-why .why-steps li { flex-direction: column; gap: 0; } .todo-why .why-steps time { width: auto; } }
"""
WHY_JS = r"""
// "Why?" on a task card (Pro mode). The answer is kept by task id, so a page swap that reopens the panel shows it at
// once and then asks again.
const whyStates = {};
function whyTime(sec) {
  const d = new Date(sec * 1000);
  const t = d.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  return (d.toDateString() === new Date().toDateString() ? 'Today'
    : d.toLocaleDateString([], {month: 'short', day: 'numeric'}) + ',') + ' ' + t;
}
function whyFill(body, state) {
  body.textContent = '';
  const add = (tag, text, cls) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    el.textContent = text;
    body.append(el);
    return el;
  };
  if (!state) { add('p', 'Loading'); return; }
  if (state.failed) { add('p', 'Assistant couldn\u2019t load this. Close it and try again.'); return; }
  if (state.message) add('p', state.message);
  if (state.steps.length) {
    const list = add('ol', '', 'why-steps');
    state.steps.forEach(step => {
      const item = document.createElement('li'), time = document.createElement('time');
      time.dateTime = new Date(step.at * 1000).toISOString();
      time.textContent = step.kind === 'now' ? 'Now' : whyTime(step.at);
      item.dataset.kind = step.kind;
      item.append(time, step.text + (step.count > 1 ? ' Last time: ' + whyTime(step.last) + '.' : ''));
      list.append(item);
    });
  }
  if (state.left_out) add('p', state.left_out);
  if (state.note) add('p', state.note);
  add('p', state.footer, 'why-foot');
}
async function whyLoad(id) {
  const panel = () => document.querySelector(`.todo-why[data-id="${CSS.escape(id)}"]`);
  whyFill(panel().querySelector('.why-body'), whyStates[id]);
  try {
    const response = await assistantPost(serverUrl('/why/' + encodeURIComponent(id)), {});
    if (!response.ok) throw new Error('refused');
    whyStates[id] = await response.json();
  } catch (error) {
    whyStates[id] = whyStates[id] || {failed: true};
  }
  const live = panel();  // the page may have been swapped while this was away
  if (live && live.open) whyFill(live.querySelector('.why-body'), whyStates[id]);
}
document.addEventListener('toggle', event => {
  const panel = event.target;
  if (!panel.matches('details.todo-why')) return;
  document.querySelector(`.td-why[data-id="${CSS.escape(panel.dataset.id)}"]`)
    .setAttribute('aria-expanded', String(panel.open));
  if (panel.open) whyLoad(panel.dataset.id);
}, true);
function whyToggle(button) {
  const panel = document.querySelector(`.todo-why[data-id="${CSS.escape(button.dataset.id)}"]`);
  panel.open = !panel.open;
}
"""


def render_todos_tab(world):
    # Read TODO state DIRECTLY from assistant-todo.json, not through the
    # world.json snapshot. world-scanner refreshes world.json every 30s, so
    # any flag flipped via the dashboard's todo-server endpoints (toggle /
    # remove / append-detail / dispatch-now) was invisible until the next
    # scanner tick. This caused the dashboard to look like flips were being
    # "reset" — the JSON was correct, world.json was stale, the renderer
    # echoed the stale value, and the auto-refresh re-displayed the stale
    # page. Reading the live JSON makes the dashboard reflect the truth on
    # the very next render call (which the server fires synchronously after
    # every mutation).
    TODO_PATH = HOME / ".claude/assistant-todo.json"
    todo = {}
    try:
        if TODO_PATH.exists():
            todo = json.loads(TODO_PATH.read_text())
    except Exception:
        todo = world.get("todo") or {}  # fall back to world.json snapshot
    if not todo:
        todo = world.get("todo") or {}
    items = todo.get("items") or []
    completed = todo.get("completed") or []
    # Group OPEN items by priority; closed items (done/deferred) shown separately.
    by_pri = {"P0": [], "P1": [], "P2": [], "P3": [], "P4": []}
    closed_in_items = []
    for it in items:
        st = it.get("status", "open")
        if st in {"done", "deferred"}:
            closed_in_items.append(it)
            continue
        p = it.get("priority", "P3")
        by_pri.setdefault(p, []).append(it)

    p0_p1 = len(by_pri["P0"]) + len(by_pri["P1"])
    sections = []
    has_why = False  # whether any card carries the Pro "Why?" button
    for label, prios in [("P0 / P1 — top", ["P0", "P1"]), ("P2 / P3 — backlog", ["P2", "P3"]), ("P4 — someday", ["P4"])]:
        bucket = []
        for pr in prios:
            bucket.extend(by_pri.get(pr, []))
        if not bucket:
            continue
        # Order within bucket: in-progress first, blocked second, open third, stale last
        order = {"in-progress": 0, "blocked": 1, "open": 2, "stale": 3}
        bucket.sort(key=lambda i: order.get(i.get("status", "open"), 99))
        rows = []
        for it in bucket:
            pro = mode.is_pro()  # Pro mode: a blocked task's reason is a tooltip, a parked task has no dispatched pill
            src = it.get("source", "")
            url = it.get("url", "")
            url_html = f' <a href="{e(url)}" class="alt-link">[link]</a>' if url else ""
            status = it.get("status", "open")
            # A blocked task's reason is its status pill's tooltip, so a parked task says why it is blocked.
            reason_tip = (f' title="{e(it.get("statusReason") or "")}"'
                          if pro and status == "blocked" and it.get("statusReason") else "")
            status_pill = f'<span class="pill status-{status}"{reason_tip}>{e(status)}</span>'
            td_id = it.get("id", "") or ""
            ad_flag = it.get("autoDispatch")
            # AUTO pill = "this should be auto-dispatched"; once dispatchedAt is set
            # the TODO has already been picked up by a workspace. Show DISPATCHED instead.
            if ad_flag:
                if pro and it.get("parkedBy"):
                    ad = ""  # parked: a session was started but nothing was typed into it, so it wasn't dispatched
                elif it.get("dispatchedAt"):
                    ad = ' <span class="pill status-in-progress" title="dispatched at ' + e(it.get("dispatchedAt", "")) + ' to ' + e(it.get("dispatchedWs", "?")) + '">dispatched</span>'
                else:
                    ad = ' <span class="pill auto-dispatch">auto</span>'
            else:
                ad = ""
            detail_text = it.get("detail") or ""
            # Per-row action toolbar — only on truly editable TODOs
            # (skip 'closed-in' historical entries shown in "Recently completed").
            if td_id:
                ad_state = "true" if ad_flag is True else ("false" if ad_flag is False else "null")
                # Three explicit segmented-set buttons. The current state is
                # highlighted via .active. Each click is an absolute set, not
                # a cycle — eliminates the "did I click once or twice?" ambiguity.
                t_active = " active" if ad_state == "true" else ""
                f_active = " active" if ad_state == "false" else ""
                n_active = " active" if ad_state == "null" else ""
                # Pro mode: what Assistant did with the task, in plain sentences (the script and styles that run it
                # are added to the page in Pro mode only, so the default page is the same as it always was).
                has_why = has_why or pro
                why_button = (f'  <button class="tool-btn td-why" data-id="{e(td_id)}" aria-expanded="false" onclick="{WHY_ONCLICK}" '
                              f'title="See what Assistant did with this task">Why?</button>') if pro else ""
                tools_html = (
                    f'<div class="todo-tools">'
                    f'  <span class="tool-label">Start automatically:</span>'
                    f'  <button class="tool-btn td-set td-set-true{t_active}" data-id="{e(td_id)}" data-value="true" title="Start this task on the next automatic check">On</button>'
                    f'  <button class="tool-btn td-set td-set-false{f_active}" data-id="{e(td_id)}" data-value="false" title="Start this task only when you choose">Off</button>'
                    f'  <button class="tool-btn td-set td-set-null{n_active}" data-id="{e(td_id)}" data-value="null" title="Ask you what to do before starting">Ask me</button>'
                    f'  <span class="tool-spacer"></span>'
                    f'  <button class="tool-btn td-dispatch" data-id="{e(td_id)}" title="Queue this task to start at the next automatic check">'
                    f'    Queue to start'
                    f'  </button>'
                    f'  <button class="tool-btn td-context-toggle" data-id="{e(td_id)}" title="Add details to this task">'
                    f'    Add details'
                    f'  </button>'
                    f'{why_button}'
                    f'  <button class="tool-btn td-remove" data-id="{e(td_id)}" title="Remove this TODO (soft-delete: moved to removed[] in the JSON)">'
                    f'    remove'
                    f'  </button>'
                    f'</div>'
                    f'<div class="todo-context" data-id="{e(td_id)}" hidden>'
                    f'  <textarea class="td-context-text" data-id="{e(td_id)}" rows="3" placeholder="Add a note. It will be saved with your name and the date."></textarea>'
                    f'  <button class="tool-btn td-context-save" data-id="{e(td_id)}">Save note</button>'
                    f'</div>'
                    + (WHY_PANEL.format(id=e(td_id)) if pro else "")
                )
            else:
                tools_html = ""
            rows.append(f"""
<div class="row todo-row" data-task-id="{e(td_id)}" tabindex="-1" data-detail="{e(detail_text if td_id else '')}">
  <div class="todo-row-main" title="{e(detail_text)}">
    <span class="pill {it.get('priority', 'P3').lower()}">{e(it.get('priority', 'P3'))}</span>
    <span class="todo-id">{e(td_id or '—')}</span>
    <span class="action-text">{status_pill}{ad} {e(it.get('title', ''))}{url_html}</span>
    <span class="outcome">{e(src)}</span>
  </div>
  {tools_html}
</div>""")
        sections.append(f"""
<div class="section">
  <h2>{label} <span class="count">{len(bucket)}</span></h2>
  <div class="feed">{''.join(rows)}</div>
</div>""")
    if completed:
        recent_done = sorted(
            (c for c in completed if c.get("closedAt")),
            key=lambda c: c.get("closedAt", ""), reverse=True,
        )[:10]
        rows = []
        for c in recent_done:
            rows.append(f"""
<div class="row todo-row kind-event">
  <span class="pill done">DONE</span>
  <span class="todo-id">{e(c.get('id', '') or '—')}</span>
  <span class="action-text">{e(c.get('title', ''))}</span>
  <span class="outcome">{e((c.get('closedAt') or '')[:10])}</span>
</div>""")
        sections.append(f"""
<div class="section">
  <h2>Recently completed <span class="count">10 newest</span></h2>
  <div class="feed">{''.join(rows)}</div>
</div>""")
    why_assets = (f'<style>{WHY_CSS}</style><script type="text/plain" id="why-source">{WHY_JS}</script>'
                  if has_why else "")
    return _dispatch_cap_notice() + why_assets + "".join(sections), p0_p1


# Held at the cap; paused because the pulse couldn't see which sessions are busy; paused because it couldn't write
# its record of what it types into sessions.
DISPATCH_NOTICE_KEYS = ("dispatch-cap-hit", "dispatch-held-no-fleet-view", "dispatch-held-no-record")


def _with_code(escaped: str, key: str = "") -> str:
    """Text between backticks, in a sentence already escaped, shown as code: a command to copy. Escaping comes
    first, so nothing inside the backticks can be markup. Only the card for a refused typing (Pro mode) has any."""
    if key != "dispatch-held-no-record":
        return escaped
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)


def _dispatch_cap_notice() -> str:
    """The pulse's "tasks held back" card, shown on the Tasks tab: held at the
    cap, or paused because it couldn't see which sessions are busy or couldn't
    record what it would type."""
    cards = load_assistant_state().get("awaiting_input") or []
    # The card for a refused typing exists in Pro mode only; the default mode shows the two it always did.
    keys = DISPATCH_NOTICE_KEYS if mode.is_pro() else DISPATCH_NOTICE_KEYS[:2]
    card = next((c for c in cards if isinstance(c, dict)
                 and c.get("key") in keys), None)
    if not card:
        return ""
    return (f'<div class="section dispatch-cap"><h2>{e(card.get("title") or "Tasks held back")}</h2>'
            f'<p class="meta">{_with_code(e(card.get("detail") or ""), card.get("key"))}</p></div>')


def _cmux_workspaces() -> dict[str, dict]:
    """Run `cmux list-workspaces --json` and return a {ws_ref: {title, color}}
    map. Graceful: any failure (cmux not running, bad JSON, timeout) returns an
    empty dict so the Fleet tab falls back to ws_ref-as-title with no color."""
    try:
        out = subprocess.run(
            ["cmux", "list-workspaces", "--json"],
            capture_output=True, text=True, timeout=8,
        )
        if out.returncode != 0 or not out.stdout.strip():
            return {}
        data = json.loads(out.stdout)
    except Exception:
        return {}
    result: dict[str, dict] = {}
    for w in data.get("workspaces", []) or []:
        ref = w.get("ref")
        if not ref:
            continue
        result[ref] = {
            "title": w.get("title") or "",
            "color": w.get("custom_color"),  # '#RRGGBB' or None
        }
    return result


def _first_sentence(text: str, max_len: int = 120) -> str:
    """First sentence of `text` (split on '. '), capped at max_len."""
    s = (text or "").strip()
    if not s:
        return ""
    for sep in (". ", ".\n", "\n"):
        idx = s.find(sep)
        if 0 < idx < max_len:
            s = s[:idx + 1] if sep.startswith(".") else s[:idx]
            break
    s = s.strip()
    if len(s) > max_len:
        s = s[:max_len - 1].rstrip() + "…"
    return s


def _overview_object(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, f"{path.name} is missing."
    except (OSError, ValueError) as exc:
        return {}, f"{path.name} could not be read: {exc}"
    if not isinstance(value, dict):
        return {}, f"{path.name} is not an object."
    return value, ""


def _overview_timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value if value > 0 else None
    if isinstance(value, str):
        parsed = parse_iso(value)
        if parsed and parsed.tzinfo:
            return parsed.timestamp()
    return None


def _overview_fresh(timestamp, now):
    return timestamp is not None and 0 <= now - timestamp <= OVERVIEW_FRESH_SECONDS


def _overview_identity(value):
    return (value or "").casefold()


def _overview_session_time(session):
    return max(_overview_timestamp((session.get(key) or {}).get("ts")) or 0
               for key in ("last_user", "last_assistant"))


def overview_cards(world):
    now = utc_now().timestamp()
    snapshot_at = _overview_timestamp(world.get("_meta", {}).get("built_at"))
    snapshot_fresh = _overview_fresh(snapshot_at, now)
    summaries = {}
    issues = []
    return_notes, note_error = session_guidance.read_notes(HOME / ".assistant/session-return-notes.json")
    if note_error:
        issues.append(note_error)
    for path in sorted((HOME / ".assistant/observer-summaries").glob("*.json")):
        summary, error = _overview_object(path)
        if error:
            issues.append(error)
            continue
        ref = summary.get("ws_ref")
        written = _overview_timestamp(summary.get("last_updated_ts") or summary.get("ts")) or 0
        previous = summaries.get(ref, {})
        previous_written = _overview_timestamp(previous.get("last_updated_ts") or previous.get("ts")) or 0
        if ref and written >= previous_written:
            summaries[ref] = summary
    backoff_path = HOME / ".assistant/back-off.json"
    backoff, error = _overview_object(backoff_path)
    if error and backoff_path.exists():
        issues.append(error)
    parked = {entry["ws_ref"]: entry for entry in backoff.get("workspaces", [])
              if entry.get("ws_ref")}
    cards = []
    seen = set()
    for workspace in world.get("workspaces", []):
        ref = workspace.get("ws_ref") or workspace.get("ref") or workspace.get("workspace_ref")
        if not ref or ref in seen:
            continue
        seen.add(ref)
        title = workspace.get("title") or ref
        workspace_id = workspace.get("workspace_id")
        surface_ids = {_overview_identity(surface.get("surface_id")) for surface in workspace.get("surfaces", [])
                       if surface.get("surface_id")}
        session_ids = set(workspace.get("session_ids", []))
        associated = [
            session for session in world.get("live_sessions", [])
            if workspace_id and _overview_identity(session.get("workspace_id")) == _overview_identity(workspace_id)
            and session.get("session_id") in session_ids
            and _overview_identity(session.get("surface_id")) in surface_ids
            and session.get("provider")
            and session.get("identity_status") == "verified"
        ]
        identities = {(_overview_identity(s["surface_id"]), s["provider"], s["session_id"]) for s in associated}
        summary = summaries.get(ref, {})
        context_at = _overview_timestamp(summary.get("observed_at"))
        observed = {(_overview_identity(s.get("surface_id")), s.get("provider"), s.get("session_id"))
                    for s in summary.get("observed_sessions", [])}
        matches = bool(workspace_id and identities and observed == identities
                       and _overview_identity(summary.get("workspace_id")) == _overview_identity(workspace_id))
        context_fresh = (matches and summary.get("observation_complete") is True
                         and context_at is not None
                         and 0 <= now - context_at <= OVERVIEW_VERDICT_KEEP_SECONDS)
        if not matches:
            summary = {}
            context_at = None
            context_fresh = False
        verdict = summary.get("verdict") or {
            "ACTIVE": "active", "DONE": "ready_for_cleanup",
            "STRANDED": "stranded", "AWAITING_USER": "needs_user",
            "BROKEN": "needs_user",
        }.get(summary.get("classification", ""), "unknown")
        associated.sort(key=_overview_session_time, reverse=True)
        latest = associated[0] if associated else {}
        guidance_context = latest.get("guidance_context") or {}
        response_record = guidance_context.get("last_response") or latest.get("last_assistant") or {}
        request_record = guidance_context.get("last_request") or latest.get("last_user") or {}
        last_reply = response_record.get("text") or ""
        last_request = request_record.get("text") or ""
        current_context = [
            session for session in associated
            if session.get("context_status") == "verified"
            and _overview_fresh(_overview_timestamp(
                session.get("context_checked_at") or session.get("context_built_at")), now)
        ]
        reply_current = latest in current_context and bool(last_reply)
        newest_turn = max((_overview_session_time(s) for s in current_context), default=0)
        if newest_turn > (context_at or 0):
            context_fresh = False
        new_request = (latest in current_context
                       and (_overview_timestamp(request_record.get("ts")) or 0)
                       > (_overview_timestamp(response_record.get("ts")) or 0))
        working = any(
            s.get("pending_tool_use") is True
            for s in current_context)
        associated_surfaces = {_overview_identity(session["surface_id"]) for session in associated}
        unknown_terminals = [
            surface for surface in workspace.get("surfaces", [])
            if surface.get("type") != "browser"
            and _overview_identity(surface.get("surface_id")) not in associated_surfaces
        ]
        tools_complete = bool(associated) and not unknown_terminals and all(
            session in current_context and session.get("pending_tool_use") is False
            for session in associated)
        recorded = [_overview_timestamp(s.get("first_recorded_at")) for s in associated]
        first_recorded = min((stamp for stamp in recorded if stamp is not None), default=None)
        pause = parked.get(ref, {})
        verified_pause = bool(workspace_id and
                              _overview_identity(pause.get("workspace_id")) == _overview_identity(workspace_id))
        uncertain_pause = bool(pause) and not verified_pause
        if verified_pause:
            lane, state = "parked", "Parked intentionally"
            action = "Before continuing, check why you paused this work."
        elif uncertain_pause:
            lane, state = "needs-you", "Pause needs confirmation"
            action = "Check whether you still want this work paused before continuing or closing."
        elif not snapshot_fresh:
            lane, state = "needs-you", "Status unknown"
            action = "Check for a recent update before deciding what to do."
        elif working:
            lane, state = "working", "Last signal: tool activity"
            action = "Look for the next result. Don't close the session while work continues."
        elif not context_fresh:
            lane = "needs-you"
            if new_request:
                state = "Request awaiting a response"
                action = "Check whether your latest request is being handled before closing."
            elif reply_current and not tools_complete:
                state = "Tool status unknown"
                action = "Check whether the current work has finished before closing."
            else:
                state = "Review the last response" if reply_current else "Status unknown"
                action = ("Read the latest reply, then choose whether to continue, finish, or pause."
                          if reply_current else "Open the workspace and check its current state.")
        elif verdict == "active":
            lane, state = "working", "In progress"
            action = summary.get("next") or "Wait for the next recorded result."
        elif verdict in ("ready_for_merge", "ready_for_cleanup") and not tools_complete:
            lane, state = "needs-you", "Tool status unknown"
            action = "Before closing, check that every conversation in this workspace has finished."
        elif verdict in ("ready_for_merge", "ready_for_cleanup"):
            lane = "ready"
            state = "Review before merging" if verdict == "ready_for_merge" else "Check before closing"
            action = ("Review the change and remaining checks before merging."
                      if verdict == "ready_for_merge" else
                      "Check the result and save a short note before closing.")
        else:
            lane = "needs-you"
            state = "Needs a decision" if verdict == "needs_user" else "Check the session"
            action = summary.get("next") or "Open the session and identify the next useful step."
        summary_text = summary.get("summary") or summary.get("summary_for_next_pulse") or ""
        evidence_at = (context_at if context_fresh else
                       _overview_timestamp(latest.get("context_checked_at") or latest.get("context_built_at")))
        card = {
            "ref": ref, "workspace_id": workspace_id, "title": title, "lane": lane, "state": state,
            "action": " ".join(action.split()),
            "summary": (summary_text if context_fresh else last_reply) or
                       "Nothing has been saved for this session yet.",
            "next": (summary.get("next") if context_fresh else None) or
                    "Read the latest reply before choosing the next step.",
            "history": summary_text if not context_fresh else "",
            "context_at": evidence_at,
            "snapshot_at": snapshot_at,
            "fresh": snapshot_fresh and (context_fresh or reply_current),
            "cwd": summary.get("cwd") or latest.get("cwd") or workspace.get("cwd") or "",
            "park_reason": pause.get("reason") or "",
            "pause_uncertain": uncertain_pause,
            "sessions": associated, "request": last_request,
            "unknown_terminals": len(unknown_terminals),
            "first_recorded_at": first_recorded,
            "unverified": bool(summaries.get(ref)) and not matches,
            "observation_current": context_fresh,
            "wrap_eligible": (snapshot_fresh and tools_complete and not pause and not new_request
                              and lane in ("needs-you", "ready")
                              and (context_fresh or reply_current)),
        }
        cards.append(session_guidance.guide_card(
            card, current_context, return_notes, snapshot_fresh=snapshot_fresh,
            tools_complete=tools_complete, new_request=new_request))
    return cards, issues, snapshot_at


def render_overview_tab(world):
    cards, issues, snapshot_at = overview_cards(world)
    now = utc_now().timestamp()
    fresh = _overview_fresh(snapshot_at, now)
    columns = [
        ("needs-you", "Needs your answer", "Questions and choices for you"),
        ("working", "Assistant tasks", "Work in progress or a next step to send"),
        ("ready", "Ready to close", "Check the result before closing"),
        ("parked", "Paused", "Work you've chosen to leave for later"),
    ]

    def render_card(card):
        ref = card["ref"]
        key = re.sub(r"[^a-zA-Z0-9_-]", "-", card["workspace_id"] or ref)
        updated = (datetime.fromtimestamp(card["context_at"], timezone.utc).isoformat()
                   if card["context_at"] else "Unknown")
        context_age = (age_str(now - card["context_at"]) + " ago"
                       if card["context_at"] else "unknown")
        disabled = "" if fresh and card["workspace_id"] else " disabled"
        pause_label = "Earlier reason for pausing (not checked)" if card["pause_uncertain"] else "Why it's paused"
        reason = (f'<dt>{pause_label}</dt><dd>{e(card["park_reason"])}</dd>'
                  if card["park_reason"] else "")
        if card["pause_uncertain"]:
            command = shlex.join([
                str(REPO / "bin/back-off.py"), "add", ref, "Paused after dashboard review",
                "--workspace-id", card["workspace_id"] or "",
            ])
            reason += (
                '<dt>Confirm the pause</dt><dd>After checking this workspace, run '
                f'<code>{e(command)}</code>. {_unpause_hint(ref)}</dd>')
        history = (f'<dt>Earlier note (may be out of date)</dt><dd>{e(card["history"])}</dd>'
                   if card["history"] else "")
        session_text = ", ".join(s.get("session_id") or s.get("tab_id") or "unidentified"
                                 for s in card["sessions"]) or "No session link has been checked"
        recorded = (datetime.fromtimestamp(card["first_recorded_at"], timezone.utc).date().isoformat()
                    if card["first_recorded_at"] else None)
        age_label = f"First seen {recorded}" if recorded else "Start date unknown"
        unverified = ("<p class=\"attention-boundary\">An earlier note couldn't be matched to this session. "
                      "It isn't used here.</p>") if card["unverified"] else ""
        incomplete = (
            '<p class="attention-boundary">Another terminal in this workspace has not been checked. '
            'Check every terminal before closing the workspace.</p>'
            if card["unknown_terminals"] else "")
        questions_html = ""
        choice_labels = []
        for question in card["questions"]:
            supplied_options = question.get("options") or []
            readable_options = [
                option for option in supplied_options
                if isinstance(option, dict) and isinstance(option.get("label"), str)
                and option["label"].strip()
            ]
            choice_labels.extend(option["label"] for option in readable_options)
            options = "".join(
                f'<li><strong>{e(option["label"])}</strong>'
                f' {e(option.get("description") or "")}</li>'
                for option in readable_options)
            warning = (
                '<p class="attention-boundary">Some question details were shortened or could not be read. '
                'Check the original question in your session before answering.</p>'
                if question.get("truncated") or len(readable_options) != len(supplied_options) else "")
            questions_html += (
                f'<div class="session-question"><p>{e(question["question"])}</p>'
                f'<ul>{options}</ul>{warning}<p class="attention-boundary">'
                "Answer in your session. This page doesn't send a reply.</p></div>")
        choices_preview = (f'<p class="attention-choices">{len(choice_labels)} choices from your session. '
                           'Expand the question to read them.</p>') if choice_labels else ""
        evidence_html = ""
        resume_html = ""
        if card["guidance_note"]:
            note = card["guidance_note"]
            evidence_items = []
            for evidence in note.get("completion_evidence") or []:
                url = evidence.get("url")
                parsed_url = urlsplit(url) if isinstance(url, str) else None
                if parsed_url and parsed_url.scheme == "https" and parsed_url.hostname == "github.com":
                    label = f'Pull request #{parsed_url.path.rsplit("/", 1)[-1]}: {evidence.get("state", "not checked").lower()}'
                    evidence_items.append(
                        f'<li><a href="{e(url)}" target="_blank" rel="noopener noreferrer">{e(label)}</a></li>')
                elif evidence.get("path"):
                    evidence_items.append(f'<li>Saved file: <code>{e(evidence["path"])}</code></li>')
                elif evidence.get("branch"):
                    evidence_items.append(
                        f'<li>Branch <code>{e(evidence["branch"])}</code>: '
                        f'{"separate working copy exists" if evidence.get("registered") else "no separate working copy listed"}</li>')
            uncertainties = note.get("uncertainties") or []
            evidence_html = (
                f'<dt>Why this next step</dt><dd>{e(note.get("rationale") or "")}</dd>'
                f'<dt>Supporting details</dt><dd><ul>{"".join(evidence_items)}</ul></dd>'
                f'<dt>What hasn\'t been checked</dt><dd>{e(" ".join(uncertainties)) or "No other checks are recorded."}</dd>')
            if note.get("who") == "agent" and note.get("next_action"):
                prompt = (
                    f"Goal: {note['goal']}\nProgress so far: {note['progress']}\n"
                    f"Next step: {note['next_action']}\n"
                    "First, check what has changed. Continue only the task already approved. "
                    "Don't merge, delete, close sessions, or send external messages without approval."
                )
                resume_html = (
                    f'<label class="resume-label">Message you can send to continue'
                    f'<textarea class="resume-prompt" readonly rows="5">{e(prompt)}</textarea></label>'
                    '<button class="btn resume-copy" onclick="copySessionPrompt(this)">Copy next step</button>'
                    '<span class="copy-result" role="status"></span>')
        display_title = card["guidance_note"]["goal"] if card["guidance_note"] else card["title"]
        return f"""
<article class="attention-card lane-{card['lane']}" id="task-{key}"
         data-workspace-ref="{e(ref)}"
         data-lane="{card['lane']}" data-evidence-at="{card['context_at'] or ''}"
         data-guidance-kind="{e(card['source_kind'])}"
         data-search="{e((card['title'] + ' ' + display_title + ' ' + card['cwd']).lower())}">
  <span class="attention-state">{e(session_guidance.STATE_LABELS.get(card['state'], card['state']))}</span>
  <h3 title="{e(card['title'])}">{e(display_title)}</h3>
  <p class="attention-progress">{e(_first_sentence(card['summary'], 150)) if card['guidance_note'] else ''}</p>
  {'<span class="attention-source">From your session:</span>' if not card['guidance_note'] and card['source_kind'] in ('Quoted from the session', 'Last session update', 'Question from your session') else ''}
  <p class="attention-next">{e(_first_sentence(card['action'], 160))}</p>
  {choices_preview}
  <span class="attention-age">{e(age_label)}</span>
  <details class="attention-context" data-context-key="{e(card['workspace_id'] or ref)}">
    <summary>{'Read the question and choices' if card['questions'] else 'Details and next step'}</summary>
    <p class="attention-expiry attention-boundary" hidden>This information is old. Check for updates before acting on it.</p>
    {questions_html}
    <dl>
      <dt>Session name</dt><dd>{e(card['title'])}</dd>
      <dt>Goal</dt><dd>{e(card['goal'] or "The original request hasn't been checked.")}</dd>
      <dt>Your last request</dt><dd>{e(card['request'] or 'No request is available.')}</dd>
      <dt>Where you left off</dt><dd>{e(card['summary'])}</dd>
      <dt>Next step</dt><dd>{e(card['next'])}</dd>
      {evidence_html}
      {history}
      {reason}
      <dt>Working folder</dt><dd>{e(card['cwd'] or 'Unknown')}</dd>
      <dt>Session IDs</dt><dd>{e(session_text)}</dd>
      <dt>Last checked</dt><dd>{e(updated)} ({e(context_age)})</dd>
    </dl>
    {resume_html}
    {unverified}
    {incomplete}
    <p class="attention-boundary">This opens the workspace. It doesn't send instructions or close anything.</p>
  </details>
  <div class="attention-actions">
    <button class="btn" data-ws="{e(ref)}" data-workspace-id="{e(card['workspace_id'] or '')}" onclick="openWs(this)" title="Show this workspace in cmux" aria-label="Go to session: {e(display_title)}"{disabled}>Go to session</button>
  </div>
</article>"""

    buckets = {key: [c for c in cards if c["lane"] == key] for key, _, _ in columns}
    lanes = []
    for key, label, hint in columns:
        items = buckets[key]
        items.sort(key=lambda c: (c["first_recorded_at"] or float("inf"), c["title"].casefold()))
        visible = "".join(render_card(c) for c in items[:OVERVIEW_VISIBLE_CARDS])
        remaining = items[OVERVIEW_VISIBLE_CARDS:]
        more = (f'<details class="attention-more" data-context-key="more-{key}">'
                f'<summary>Show {len(remaining)} more</summary>'
                f'{"".join(render_card(c) for c in remaining)}</details>') if remaining else ""
        lanes.append(
            f'<section class="attention-lane lane-{key}" data-lane="{key}"><h2>{label} '
            f'<span class="attention-count">{len(items)}</span></h2>'
            f'<p class="attention-hint">{hint}</p>{visible}{more}'
            f'{"" if items else "<p class=attention-empty>Nothing here.</p>"}</section>')
    secondary = []
    for key, label, hint in (
            ("updates", "Updates to read", "No question for you is confirmed here."),
            ("unknown", "Sessions not checked yet", "Missing information doesn't mean you need to make a decision.")):
        items = [card for card in cards if card["lane"] == key]
        secondary.append(
            f'<details class="secondary-sessions" data-context-key="secondary-{key}"'
            f'{"" if items else " hidden"}><summary>{label} '
            f'<span class="secondary-count">{len(items)}</span></summary>'
            f'<section class="attention-lane lane-{key}" data-lane="{key}">'
            f'<h2>{label}<span class="attention-count">{len(items)}</span></h2>'
            f'<p class="attention-hint">{hint}</p>'
            f'{"".join(render_card(card) for card in items)}</section></details>')
    errors = (f'<details class="attention-errors"><summary>Some notes couldn\'t be read '
              f'({len(issues)})</summary><p>{"<br>".join(e(i) for i in issues)}</p></details>'
              if issues else "")
    finish_html = render_finish_prompt(world, cards, fresh)
    return f"""
<div class="attention-intro">
  <div><p class="attention-eyebrow">Your cmux sessions</p>
    <h2>Choose what to finish next.</h2>
    <p class="session-scope" data-workspace-count="{len(cards)}">{len(cards)} cmux workspaces in the saved list. GitHub alerts aren't included.</p>
    <p>Open a card to see what's done and what comes next.</p></div>
  <label class="attention-filter">Find your work
    <input id="attention-search" type="search" placeholder="Task or folder"
           oninput="filterAttention(this.value)">
  </label>
</div>
<div id="finish-current">{finish_html}</div>
<aside class="finish-prompt" id="finish-outdated" hidden>
  <strong>Check for updates before closing anything</strong>
  <p>This information is old. Reload the page to see the latest saved update.</p>
</aside>
<div class="attention-board">{''.join(lanes)}</div>
<div class="secondary-session-list">{''.join(secondary)}</div>
<p id="attention-search-empty" hidden>No matching tasks. Clear the search to see your work.</p>
{errors}
<p class="attention-footnote">Each card is one cmux workspace. It can contain several conversations. GitHub notifications are counted separately.</p>
""", len(cards)


def render_finish_prompt(world, cards, fresh):
    if not fresh:
        return ('<aside class="finish-prompt" id="finish-prompt">'
                '<strong>Before starting something new</strong>'
                "<p>Check for a recent update first. This information is too old to tell you what's safe to close.</p>"
                '</aside>')
    todo_path = HOME / ".claude/assistant-todo.json"
    todos, error = _overview_object(todo_path)
    if error and not todo_path.exists():
        todos = world.get("todo", {})
        error = ""
    candidates = []
    invalid_dates = 0
    paused_refs = {card["ref"] for card in cards if card["lane"] in ("working", "parked")
                   or card["pause_uncertain"]}
    today = utc_now().date()
    for item in todos.get("items", []):
        if item.get("status", "open") not in ("open", "blocked", "stale"):
            continue
        if item.get("dispatchedWs") in paused_refs:
            continue
        created = item.get("createdAt")
        if not isinstance(created, str):
            continue
        try:
            created_date = datetime.fromisoformat(created.replace("Z", "+00:00")).date()
        except ValueError:
            invalid_dates += 1
            continue
        if created_date < today:
            candidates.append((created_date, item.get("id", ""), item))
    candidates.sort(key=lambda row: (row[0], row[1]))
    ready = [card for card in cards if card["lane"] == "ready" and card["wrap_eligible"]]
    older_sessions = [card for card in cards if card["first_recorded_at"]
                      and datetime.fromtimestamp(card["first_recorded_at"], timezone.utc).date() < today
                      and card["wrap_eligible"]]
    older_sessions.sort(key=lambda card: (card["lane"] != "ready", card["first_recorded_at"]))
    if older_sessions:
        card = older_sessions[0]
        heading = "Finish an older session before starting another"
        title = card["guidance_note"]["goal"] if card["guidance_note"] else card["title"]
        recorded = datetime.fromtimestamp(card["first_recorded_at"], timezone.utc).date().isoformat()
        text = f"First seen {recorded}. {card['action']}"
        key = re.sub(r"[^a-zA-Z0-9_-]", "-", card["workspace_id"] or card["ref"])
        link = f'<button class="btn" onclick="revealAttention(\'task-{key}\')">Review this session</button>'
        evidence_at = card["context_at"]
    elif ready:
        card = ready[0]
        heading = "You may be able to finish this task"
        title = card["guidance_note"]["goal"] if card["guidance_note"] else card["title"]
        text = card["action"]
        key = re.sub(r"[^a-zA-Z0-9_-]", "-", card["workspace_id"] or card["ref"])
        link = f'<button class="btn" onclick="revealAttention(\'task-{key}\')">Review this task</button>'
        evidence_at = card["context_at"]
    elif candidates:
        created_date, task_id, item = candidates[0]
        heading = "Finish one older task before adding another"
        title = item.get("title") or task_id
        text = f"Added {created_date.isoformat()}. Finish it, note what's stopping it, or pause it."
        link = (f'<button class="btn" data-task-id="{e(task_id)}" '
                'onclick="openPending(this.dataset.taskId)">Review this task</button>')
        evidence_at = _overview_timestamp(world.get("_meta", {}).get("built_at"))
    else:
        heading = "Before starting something new"
        title = "Give unfinished work a clear next step."
        text = "Let useful work continue. For the rest, choose what to finish, pause, or check."
        link = ""
        evidence_at = _overview_timestamp(world.get("_meta", {}).get("built_at"))
    if error:
        text += " Pending-task dates could not be loaded."
    if invalid_dates:
        text += f" {invalid_dates} task dates need checking."
    return (f'<aside class="finish-prompt" id="finish-prompt" data-evidence-at="{evidence_at or ""}">'
            f'<strong>{heading}</strong>'
            f'<p class="finish-title">{e(_first_sentence(title, 120))}</p>'
            f'<p>{e(text)}</p>{link}</aside>')


def _latest_receipt(ws_ref: str) -> dict | None:
    """Newest work receipt for ws_ref (by mtime), parsed, or None. Mirrors
    write-receipt.py's slug convention (workspace:43 -> workspace-43)."""
    import glob
    slug = ws_ref.replace(":", "-")
    matches = glob.glob(str(RECEIPTS_DIR / f"{slug}-*.json"))
    if not matches:
        return None
    try:
        latest = max(matches, key=os.path.getmtime)
        return json.loads(Path(latest).read_text())
    except Exception:
        return None


def _receipt_badge_html(receipt: dict | None) -> str:
    """Quality badge + PR link + reviewer status for a DONE card.

    Dot rules (match the build spec):
      green  : ci_status=green AND reviewer_approved=true
      red    : ci_status=red   OR  outcome=abandoned
      yellow : ci_status=green OR  reviewer_approved=true (partial)
      grey   : no receipt
    Order matters: red (a known-bad signal) wins over a partial-green.
    """
    if not receipt:
        return ('<div class="receipt-badge receipt-none">'
                '<span class="receipt-dot grey"></span>'
                '<span class="receipt-label">no receipt</span></div>')

    ci = receipt.get("ci_status")
    approved = receipt.get("reviewer_approved")
    outcome = receipt.get("outcome")
    if ci == "red" or outcome == "abandoned":
        dot = "red"
    elif ci == "green" and approved is True:
        dot = "green"
    elif ci == "green" or approved is True:
        dot = "yellow"
    else:
        dot = "grey"

    parts = [f'<span class="receipt-dot {dot}"></span>']
    # PR link, if any.
    pr_url = receipt.get("pr_url")
    pr_number = receipt.get("pr_number")
    if pr_url and pr_number:
        parts.append(
            f'<a class="receipt-pr" href="{e(pr_url)}" target="_blank" '
            f'rel="noopener">PR #{e(str(pr_number))}</a>')
    # Reviewer status.
    if approved is True:
        parts.append('<span class="receipt-rev approved">approved</span>')
    elif approved is False:
        parts.append('<span class="receipt-rev pending">not approved</span>')
    # CI status word, when known.
    if ci in ("green", "red"):
        parts.append(f'<span class="receipt-ci ci-{ci}">CI {ci}</span>')
    return f'<div class="receipt-badge">{"".join(parts)}</div>'


def render_fleet_tab():
    """Kanban board of every workspace the Observer reported a candidate action
    for, grouped into four columns by classification:

      ACTIVE     — ACTIVE classification or kind=noop (running, no action yet)
      NEEDS YOU  — AWAITING_USER classification or kind=emit-card (your decision)
      STRANDED   — STRANDED or BROKEN classification (manual intervention)
      DONE       — DONE classification (finished, may need cleanup)

    Data: observer-latest-report.json -> candidate_actions[] (classification +
    evidence + summary), merged by ws_ref with `cmux list-workspaces --json`
    (title + custom_color). cmux unavailable -> ws_ref as title, no color.

    Returns (html, total_card_count). Degrades gracefully if the report is
    missing/malformed — never raises."""
    COLUMNS = [
        ("active",    "ACTIVE",    "Running · no action yet"),
        ("needs_you", "NEEDS YOU", "Waiting on your decision"),
        ("stranded",  "STRANDED",  "Needs manual intervention"),
        ("done",      "DONE",      "Finished · may need cleanup"),
    ]

    # ─── Load observer report; degrade gracefully on any failure ───
    if not OBSERVER_REPORT.exists():
        return (
            '<div class="fleet-unavailable">Observer data unavailable — '
            'report file not found (last updated: unknown)</div>'
        ), 0
    try:
        report = json.loads(OBSERVER_REPORT.read_text())
    except Exception:
        try:
            mtime = datetime.fromtimestamp(
                OBSERVER_REPORT.stat().st_mtime, timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S UTC")
        except Exception:
            mtime = "unknown"
        return (
            f'<div class="fleet-unavailable">Observer data unavailable — '
            f'report malformed (last updated: {e(mtime)})</div>'
        ), 0

    cmux = _cmux_workspaces()

    # Classification → column key. ACTIVE/noop → active, AWAITING_USER/emit-card
    # → needs_you, STRANDED/BROKEN → stranded, DONE → done.
    CLASS_TO_COL = {
        "ACTIVE": "active",
        "AWAITING_USER": "needs_you",
        "STRANDED": "stranded",
        "BROKEN": "stranded",
        "DONE": "done",
    }

    # Merge candidate_actions by ws_ref. A workspace can appear in several
    # actions (e.g. status-flip + cleanup for the same stranded slot); keep the
    # first action seen for each ws_ref so each workspace is one card.
    cards: dict[str, dict] = {}
    for a in report.get("candidate_actions", []) or []:
        params = a.get("params") or {}
        ws_ref = params.get("ws_ref") or a.get("_source_ws")
        if not ws_ref:
            continue
        classification = (a.get("_classification") or "").upper()
        kind = a.get("kind") or ""
        # Column: classification first, then kind as a fallback signal.
        col = CLASS_TO_COL.get(classification)
        if col is None:
            if kind == "noop":
                col = "active"
            elif kind == "emit-card":
                col = "needs_you"
            else:
                col = "stranded"  # unknown → safest bucket for attention
        if ws_ref in cards:
            continue
        ws_info = cmux.get(ws_ref) or {}
        evidence = a.get("evidence") or ""
        summary = a.get("summary") or ""
        cards[ws_ref] = {
            "ws_ref": ws_ref,
            "title": ws_info.get("title") or ws_ref,
            "color": ws_info.get("color"),
            "col": col,
            "summary": summary,
            "evidence": evidence,
        }

    # Bucket cards into columns.
    buckets: dict[str, list] = {key: [] for key, _, _ in COLUMNS}
    for c in cards.values():
        buckets.setdefault(c["col"], []).append(c)

    total = len(cards)

    # ─── Render each column ───
    col_html = []
    for key, label, subtitle in COLUMNS:
        items = buckets.get(key, [])
        # Stable order: by ws_ref number, so the board doesn't reshuffle.
        def _ws_num(c):
            try:
                return int(str(c["ws_ref"]).split(":")[-1])
            except Exception:
                return 1 << 30
        items.sort(key=_ws_num)

        card_html = []
        for c in items:
            color = c["color"] or "#888"
            # First sentence of evidence = "what the work is".
            what = _first_sentence(c["evidence"] or c["summary"], 120)
            # Action needed = summary trimmed (only for NEEDS YOU / STRANDED).
            action_html = ""
            if key in ("needs_you", "stranded") and c["summary"]:
                act = c["summary"]
                if len(act) > 100:
                    act = act[:99].rstrip() + "…"
                action_html = (
                    f'<div class="fleet-card-action">{e(act)}</div>'
                )
            what_html = (
                f'<div class="fleet-card-what">{e(what)}</div>' if what else ""
            )
            # DONE cards carry a work-receipt quality badge: green/yellow/red
            # dot + PR link + reviewer status, or muted "no receipt" if none.
            receipt_html = ""
            if key == "done":
                receipt_html = _receipt_badge_html(_latest_receipt(c["ws_ref"]))
            card_html.append(
                f'<div class="fleet-card fleet-card-{key}" '
                f'style="border-left-color:{e(color)}">'
                f'  <div class="fleet-card-title" title="{e(c["title"])}">{e(c["title"])}</div>'
                f'  {what_html}'
                f'  {action_html}'
                f'  {receipt_html}'
                f'  <div class="fleet-card-ref">{e(c["ws_ref"])}</div>'
                f'</div>'
            )
        body = "".join(card_html) if card_html else (
            '<div class="fleet-col-empty">Nothing here</div>'
        )
        col_html.append(
            f'<div class="fleet-col fleet-col-{key}">'
            f'  <div class="fleet-col-head">'
            f'    <span class="fleet-col-label">{e(label)}</span>'
            f'    <span class="fleet-col-count">{len(items)}</span>'
            f'  </div>'
            f'  <div class="fleet-col-sub">{e(subtitle)}</div>'
            f'  <div class="fleet-col-body">{body}</div>'
            f'</div>'
        )

    return f'<div class="fleet-board">{"".join(col_html)}</div>', total


def render_pulse_alert() -> str:
    """A top-of-page alert when bin/run-pulse.py refused to start the pulse and
    no pulse has run since. Empty string when there's nothing to show."""
    try:
        record = json.loads((HOME / ".assistant/pulse-preflight.json").read_text())
        failed_at, error = float(record["failed_at"]), str(record["error"])
    except (OSError, ValueError, TypeError, KeyError):
        return ""
    try:
        last_ts = float(json.loads((HOME / ".assistant/heartbeat.json").read_text())
                        .get("last_pulse_ts") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        last_ts = 0
    if failed_at <= last_ts:
        return ""
    return ('<div class="pulse-health pulse-bad" role="alert">'
            '<span class="pulse-dot"></span>'
            f'<span class="pulse-text">Pulse can\'t start: {e(error[:200])}</span>'
            '</div>')


def render_pulse_health() -> str:
    """One-line banner showing whether the assistant-pulse cron is alive.
    Reads ~/.assistant/heartbeat.json and color-codes by age:
      < 10 min  → green  (healthy)
      < 30 min  → amber  (slow)
      >=30 min  → red    (probably broken; user should investigate)
    Also surfaces last pulse_idx and which orchestrator wrote the heartbeat
    (python-mechanical = pulse.py, sonnet-4-6-1m = legacy LLM Assistant)."""
    hb_path = HOME / ".assistant/heartbeat.json"
    if not hb_path.exists():
        return ('<div class="pulse-health pulse-bad">'
                '<span class="pulse-dot"></span>'
                '<span class="pulse-text">No heartbeat — Assistant has never run</span>'
                '</div>')
    try:
        hb = json.loads(hb_path.read_text())
    except Exception:
        return ('<div class="pulse-health pulse-bad">'
                '<span class="pulse-dot"></span>'
                '<span class="pulse-text">heartbeat.json unreadable</span>'
                '</div>')
    last_ts = int(hb.get("last_pulse_ts") or 0)
    if not last_ts:
        return ('<div class="pulse-health pulse-bad">'
                '<span class="pulse-dot"></span>'
                '<span class="pulse-text">heartbeat present but no last_pulse_ts</span>'
                '</div>')
    age_sec = max(0, int(utc_now().timestamp() - last_ts))
    if age_sec < 600:
        cls = "pulse-ok"
        msg = "Pulse healthy"
    elif age_sec < 1800:
        cls = "pulse-warn"
        msg = "Pulse slow"
    else:
        cls = "pulse-bad"
        msg = "Pulse stale — orchestrator may be down"
    if age_sec < 60:
        age_str = f"{age_sec}s"
    elif age_sec < 3600:
        age_str = f"{age_sec // 60}m"
    elif age_sec < 86400:
        age_str = f"{age_sec // 3600}h{(age_sec % 3600) // 60}m"
    else:
        age_str = f"{age_sec // 86400}d"
    pulse_idx = hb.get("pulse_idx", "?")
    model = hb.get("model", "?")
    return (
        f'<div class="pulse-health {cls}" data-pulse-at="{last_ts}">'
        f'<span class="pulse-dot"></span>'
        f'<span class="pulse-text">{msg}</span>'
        f'<span class="pulse-meta">last pulse {age_str} ago · #{pulse_idx} · {e(str(model))}</span>'
        f'</div>'
    )


def _known_connectors_registry():
    """The wave-1 connector registry (display name + how-to-connect hint) from
    the connector base — the SINGLE source, so the panel can list a connector
    that has never run. Imported the standalone way (put src/ on the path); any
    failure yields an empty registry and the panel simply renders whatever
    connectors world.json carries (never breaks)."""
    try:
        if str(REPO / "src") not in sys.path:
            sys.path.insert(0, str(REPO / "src"))
        from assistant import connector as _c  # noqa: PLC0415
        return list(_c.KNOWN_CONNECTORS)
    except Exception:  # noqa: BLE001 — the panel must never break the page
        return []


def render_work_queue_tab():
    """Pro mode: a link to the Work queue page and when it last refreshed."""
    try:
        port = work_queue_config.port(work_queue_config.load())
    except (OSError, ValueError) as exc:
        return f'<div class="empty">The Work queue can\'t read its settings: {e(str(exc))}</div>'
    state = work_queue_config.read_json(work_queue_config.data_dir() / "refresh-status.json", {})
    last = f"Last refreshed {state['finished']}." if state.get("finished") else "Not refreshed yet."
    problem = f" Last refresh problems: {state['error']}" if state.get("error") else ""
    return (f'<div class="empty">The Work queue merges your linked Slack, email, GitHub, and calendar sources into '
            f'one list you clear. <a href="http://127.0.0.1:{port}/" target="_blank" rel="noopener noreferrer">'
            f'Open the Work queue</a><p class="meta">{e(last + problem)} Link a source with '
            '<code>bin/work-queue-setup.py link &lt;source&gt;</code>.</p></div>')


def render_connections_panel(world):
    """The Connections panel (Keel M5): every KNOWN connector + its tri-state,
    so the user sees what they are connected to and what is merely available.

    Reads the SAME world.json `connectors` block the brief health section is
    derived from (single source of truth — world-scanner already classified each
    with the connector base's classify_connector; no new polling here). Optional
    connectors are honest:
      * Connected (ok)              — green dot, last-poll relative time + token
                                      expiry if present.
      * Available, not connected    — muted dot + the how-to-connect hint;
        (not_configured)             informational, NEVER styled as an error.
      * Needs attention (error)     — amber dot + the stale/expired/error reason.

    A brand-new install with nothing configured renders EVERY connector as
    "available, not connected" — an honest empty state, not blank, not an error.
    Every connector-derived string (name, hint, error text, token expiry) is
    escaped with html.escape(quote=True) — connector `errors` can carry upstream
    text and are an XSS vector into the dashboard (M3's F-class lesson). The
    whole body is fenced: any failure degrades to a small message and never
    breaks the page (M0/M3), exactly like render_brief_tab / render_fleet_tab.
    Returns (html, n_connected)."""
    try:
        return _render_connections_panel_inner(world)
    except Exception as exc:  # noqa: BLE001
        return (f'<div class="empty">Connections unavailable — '
                f'{e(str(exc)[:200])}.</div>'), 0


def _render_connections_panel_inner(world):
    registry = _known_connectors_registry()
    meta = {c.get("name"): c for c in registry if isinstance(c, dict)}
    world_conns = world.get("connectors")
    if not isinstance(world_conns, dict):
        world_conns = {}

    # Enumerate the registry FIRST (stable order, so a never-run connector still
    # shows), then any extra connector world.json carries that isn't registered.
    names = [c.get("name") for c in registry if isinstance(c, dict) and c.get("name")]
    for name in sorted(world_conns):
        if name not in names:
            names.append(name)

    rows = []
    n_connected = 0
    for name in names:
        view = world_conns.get(name)
        if not isinstance(view, dict):
            view = {"status": "not_configured"}  # known but never ran
        status = view.get("status") or "not_configured"
        info = meta.get(name) or {}
        display = info.get("display") or name
        hint = info.get("hint") or ""

        if status == "ok":
            n_connected += 1
            dot_cls, state_cls, state_label = "ok", "ok", "Connected"
            age = age_str(view.get("age_sec")) if view.get("age_sec") is not None \
                else (e(str(view.get("last_poll") or "?")))
            detail = f'last poll {e(age)}'
            texp = view.get("token_expiry")
            if texp:
                detail += f' · token expiry {e(str(texp))}'
        elif status == "error":
            dot_cls, state_cls, state_label = "attention", "attention", "Needs attention"
            if view.get("token_expired"):
                reason = "OAuth token expired — re-authorize"
            elif view.get("stale"):
                reason = "no recent poll — connector may be down"
            else:
                reason = "polling error"
            errs = view.get("errors")
            if not isinstance(errs, list):
                # F4 defense-in-depth: a wrong-typed errors field must degrade
                # THIS row, never crash errs[:3] and let the fence blank the
                # WHOLE panel (healthy rows included). classify_connector already
                # coerces to a list; the panel never trusts its input either.
                errs = [] if errs in (None, "") else [str(errs)]
            if errs:
                # Upstream/API text — escape (quote=True) against XSS (M3 F-class).
                reason += " · " + "; ".join(e(str(x)) for x in errs[:3])
            else:
                reason = e(reason)
            detail = reason
        else:  # not_configured — available, NEVER an error
            dot_cls, state_cls, state_label = "available", "available", "Available"
            detail = e(hint) if hint else "not connected"

        rows.append(
            f'<div class="conn-row">'
            f'<span class="conn-dot {dot_cls}"></span>'
            f'<span class="conn-name">{e(display)}</span>'
            f'<span class="conn-state {state_cls}">{state_label}</span>'
            f'<span class="conn-detail">{detail}</span>'
            f'</div>')

    if not rows:
        body = ('<div class="empty">No connectors known yet — the connector '
                'registry is empty.</div>')
    else:
        body = f'<div class="conn-list">{"".join(rows)}</div>'
    html = f"""
<div class="section">
  <h2>Connections <span class="count">{n_connected} connected</span></h2>
  <div class="meta">optional read-only sources · connect any time · derived from world.json (delete-safe)</div>
  {body}
</div>
"""
    return html, n_connected


def _slack_href(url):
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        return "#"
    if parts and parts.scheme == "https" and parts.hostname and not any(c.isspace() for c in url):
        return e(url)
    return "#"


def _slack_local_time(value, fmt="%b %d, %H:%M"):
    """A stored UTC time in this machine's local time, or "" if unreadable."""
    when = parse_iso(value) if isinstance(value, str) else None
    if when is None:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone().strftime(fmt)


def _slack_focus_row(item, action=None):
    tag = '<span class="sf-tag">@you</span>' if item.get("mention") else ""
    meta = [x for x in (item.get("why"), item.get("channel"), item.get("who"),
                        _slack_local_time(item.get("last"))) if x]
    if action == "undo" and _slack_local_time(item.get("done_at")):
        meta.append("checked off " + _slack_local_time(item["done_at"]))
    effort = item.get("effort")
    pill = f'<span class="sf-effort sf-{e(effort.lower())}">{e(effort)}</span>' if effort in ("Quick", "Small", "Medium") else ""
    button = ""
    if action:
        done = action == "done"
        button = (f'<button class="btn sf-mark" data-fp="{e(item["fp"])}" data-done="{str(done).lower()}" '
                  f'onclick="slackFocusMark(this)">{"Done" if done else "Undo"}</button>')
    return (f'<div class="sf-row"><a class="sf-link" href="{_slack_href(item.get("link"))}" target="_blank" '
            f'rel="noopener noreferrer"><span class="sf-title">{tag}{e(item.get("text") or "")}</span>'
            f'<span class="sf-meta">{e(" · ".join(meta))}</span></a>{pill}{button}</div>')


def render_slack_focus_tab():
    """The Slack tab: the threads where the next move is yours, ported from the
    focus board. Reads ~/.assistant/slack-focus/ through slack_focus.board.
    Every Slack-derived string is escaped. Any failure degrades to one message.
    Returns (html, n_do_first or None)."""
    try:
        return _render_slack_focus_tab_inner()
    except Exception as exc:  # noqa: BLE001 — the tab must never break the page
        return (f'<div class="empty">The Slack list is unavailable: {e(str(exc)[:200])}.</div>'), None


def _render_slack_focus_tab_inner():
    from assistant.slack_focus import board  # noqa: PLC0415

    view = board.load(HOME)
    state = view["state"]
    running = bool(state.get("running"))
    button = (f'<button class="btn" id="sf-refresh" onclick="slackFocusRefresh()"'
              f'{" disabled" if running else ""}>{"Refreshing…" if running else "Refresh from Slack"}</button>')
    focus = view["focus"]
    if focus:
        pulled = _slack_local_time(focus.get("generated")) or "at an unknown time"
        how = ("A model wrote the titles and set aside noise." if view["judged"]
               else "The model didn't run, so these rows aren't summarized.")
        status = f'Last pulled {e(pulled)} from the last {e(str(focus.get("window_days", "?")))} days. {how}'
    else:
        status = "Not checked yet. Select Refresh from Slack to build your list."
    if running:
        status = f'Refreshing: {e(state.get("phase") or "Starting")}.'
    error = ""
    if state.get("ok") is False and not running:
        error = (f'<p class="sf-error" role="status">The last refresh didn\'t finish: '
                 f'{e(str(state.get("error") or "unknown error"))}</p>')
    count = f' <span class="count">{view["do_first"]} to do first</span>' if focus else ""
    head = (f'<div class="sf-head"><h2>{e(view["title"])}{count}</h2>'
            f'<div class="sf-controls">{button}<span class="meta" id="sf-status" role="status">{status}</span></div>'
            f'</div>{error}')
    if view["problem"]:
        body = f'<div class="empty sf-setup">{e(view["problem"])} Fix it, then refresh.</div>'
    elif not view["configured"]:
        body = ('<div class="empty sf-setup">Set up the Slack list: add a <code>slack_focus</code> block to '
                '<code>~/.assistant/comms/config.json</code> and export <code>SLACK_USER_TOKEN</code> in '
                '<code>~/.zprofile</code>. The README lists every setting.</div>')
    elif not focus:
        body = '<div class="empty">Nothing pulled from Slack yet.</div>'
    else:
        lanes = []
        for name, cls, hint, items in view["lanes"]:
            rows = "".join(_slack_focus_row(i, "done") for i in items) \
                or '<p class="sf-none">Nothing here.</p>'
            lanes.append(f'<div class="sf-lane sf-{cls}"><h3>{e(name)} <span class="count">{len(items)}</span></h3>'
                         f'<p class="meta">{e(hint)}</p><div class="sf-list">{rows}</div></div>')
        extras = (
            ("sf-done", "Done by you", "Comes back if its thread gets a new reply.",
             [_slack_focus_row(i, "undo") for i in view["done_by_you"]]),
            ("sf-read", "Just read", "Worth knowing. No reply needed.",
             [_slack_focus_row(i) for i in view["read"]]),
            ("sf-aside", "Set aside", "The model found nothing for you to do here. Scan them to be sure.",
             [_slack_focus_row(i) for i in view["set_aside"]]),
            ("sf-resolved", "Auto-resolved", "A linked pull request or ticket closed.",
             [_slack_focus_row(i) for i in view["handled"]]),
        )
        details = "".join(
            f'<details class="sf-more" data-context-key="{key}"><summary>{e(label)} '
            f'<span class="count">{len(rows)}</span></summary><p class="meta">{e(hint)}</p>'
            f'<div class="sf-list">{"".join(rows) or "<p class=sf-none>Nothing here.</p>"}</div></details>'
            for key, label, hint, rows in extras)
        body = "".join(lanes) + details
    html = (f'<div class="section" id="slack-focus" data-running="{str(running).lower()}">'
            f'{head}{body}</div>')
    return html, (view["do_first"] if focus else None)


def page_token() -> str:
    """The token to embed in the page. Any trouble with the token file leaves it empty: the page still renders
    and works over http; only the local-file copy's buttons are refused until the file is fixed."""
    try:
        return apitoken.ensure()
    except Exception:
        return ""


def render():
    if not WORLD_PATH.exists():
        DASHBOARD_HTML.write_text("<h1>world.json not present yet — Scanner hasn't run.</h1>")
        return
    world = json.loads(WORLD_PATH.read_text())
    pro = mode.is_pro()
    awaiting_n = None
    overview_html, overview_n = render_overview_tab(world)
    todos_html, p0_p1 = render_todos_tab(world)
    workspaces_html, ws_n = render_workspaces_tab()
    slack_html, slack_n = render_slack_focus_tab()
    slack_count = f' <span class="tab-count">{slack_n}</span>' if slack_n is not None else ""
    tabs = [("overview", f'Sessions <span class="tab-count" title="cmux workspaces in the saved list">{overview_n}</span>',
             overview_html)]
    if pro:
        decisions_html, awaiting_n = render_decisions_tab(world)
        fleet_html, fleet_n = render_fleet_tab()
        brief_html, _ = render_brief_tab()
        connections_html, connected_n = render_connections_panel(world)
        tabs += [
            ("brief", "Notifications", brief_html),
            ("decisions", f'Decisions <span class="tab-count">{awaiting_n}</span>'
             if awaiting_n is not None else "Saved requests", decisions_html),
        ]
    tabs.append(("workspaces", "Session details", workspaces_html))
    if pro:
        tabs += [
            ("fleet", f'Background work <span class="tab-count">{fleet_n}</span>', fleet_html),
            ("connections", f'Connected apps <span class="tab-count">{connected_n}</span>', connections_html),
            ("work-queue", "Work queue", render_work_queue_tab()),
        ]
    tabs += [("slack", f"Slack{slack_count}", slack_html),
             ("todos", f'Tasks <span class="tab-count">{p0_p1}</span>', todos_html)]
    tab_buttons = "\n".join(
        f'  <button class="tab" data-tab="{name}" onclick="showTab(\'{name}\')">\n    {label}\n  </button>'
        for name, label, _ in tabs)
    tab_panels = "\n\n".join(
        f'<div class="tab-panel" data-panel="{name}">\n{panel}\n</div>' for name, _, panel in tabs)
    pulse_health_html = render_pulse_health()
    mode_html = render_mode_switch(pro, mode.config_error()) + render_observer_setting()
    # These three jobs only run in Pro mode, so default mode doesn't list a
    # setting that would do nothing there.
    mode_html += render_job_settings() if pro else ""
    pulse_alert_html = (render_pulse_alert() + render_restart_alert() + render_log_trim_notice()
                        + render_failure_alerts(world=world))
    counts = world.get("counts", {})
    snapshot_at = _overview_timestamp(world.get("_meta", {}).get("built_at"))
    rendered_at = utc_now().timestamp()

    css = """
/* ────────────────────────────────────────────────────────────────────
   Linear/Vercel-style refined dark UI. System sans for body, monospace
   for code-y bits (ws_ref, td-IDs, timestamps). Generous whitespace,
   subtle borders, softly-glowing verdict pills.
   ──────────────────────────────────────────────────────────────────── */
:root {
  --bg:           #0a0a0d;
  --panel:        #13141a;
  --panel-2:      #181922;
  --line:         rgba(255,255,255,0.06);
  --line-strong:  rgba(255,255,255,0.10);
  --hover:        rgba(255,255,255,0.025);
  --text:         #ededf0;
  --text-2:       #c9cad1;
  --muted:        #7c7e8a;
  --muted-2:      #5a5c66;

  --green:        #5fd97a;
  --green-bg:     rgba(95,217,122,0.12);
  --green-glow:   rgba(95,217,122,0.18);

  --amber:        #f0b330;
  --amber-bg:     rgba(240,179,48,0.12);
  --amber-glow:   rgba(240,179,48,0.18);

  --red:          #e96b6b;
  --red-bg:       rgba(233,107,107,0.12);
  --red-glow:     rgba(233,107,107,0.18);

  --blue:         #6bbef0;
  --blue-bg:      rgba(107,190,240,0.12);
  --blue-glow:    rgba(107,190,240,0.18);

  --purple:       #b06bf0;
  --purple-bg:    rgba(176,107,240,0.12);
  --purple-glow:  rgba(176,107,240,0.20);

  --pink:         #e96be9;

  --sans:         -apple-system, BlinkMacSystemFont, "Inter", "SF Pro Text",
                  system-ui, "Segoe UI", Roboto, sans-serif;
  --mono:         "Geist Mono", "JetBrains Mono", "SF Mono", ui-monospace,
                  Menlo, Consolas, monospace;
}

* { box-sizing:border-box; }
html, body { background:var(--bg); color:var(--text); margin:0; padding:0; }
body {
  font: 13px/1.55 var(--sans);
  padding: 28px 32px 48px;
  font-feature-settings: "ss01", "cv11";
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
}

h1 {
  font: 600 18px/1.2 var(--sans);
  letter-spacing: -0.01em;
  margin: 0 0 4px;
}
.meta {
  font: 11px/1.5 var(--mono);
  color: var(--muted);
  margin-bottom: 22px;
  letter-spacing: 0;
}

/* ─── Pulse-health banner ─── */
.pulse-health {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 8px 0 16px;
  padding: 8px 12px;
  border-radius: 5px;
  font-size: 13px;
  border: 1px solid var(--line);
}
.pulse-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
}
.pulse-text {
  font-weight: 600;
  letter-spacing: 0.01em;
}
.pulse-meta {
  margin-left: auto;
  font-size: 11px;
  font-family: 'Geist Mono', 'SF Mono', monospace;
  opacity: 0.75;
}
.pulse-ok {
  background: rgba(46, 160, 67, 0.06);
  border-color: rgba(46, 160, 67, 0.25);
  color: #4cd778;
}
.pulse-ok .pulse-dot {
  background: #2ea043;
  box-shadow: 0 0 6px rgba(46, 160, 67, 0.55);
}
.pulse-warn {
  background: rgba(255, 184, 108, 0.06);
  border-color: rgba(255, 184, 108, 0.28);
  color: #ffc471;
}
.pulse-warn .pulse-dot {
  background: #d4a04c;
}
.mode-error { color: var(--red); }
.pulse-bad {
  background: rgba(220, 60, 60, 0.08);
  border-color: rgba(220, 60, 60, 0.32);
  color: #ff7777;
}
.pulse-bad .pulse-dot {
  background: #d83a3a;
  box-shadow: 0 0 6px rgba(220, 60, 60, 0.6);
}

/* ─── Tab nav: Linear-style underline ─── */
.tabs {
  display: flex;
  gap: 4px;
  border-bottom: 1px solid var(--line);
  margin-bottom: 24px;
  padding: 0;
}
.tab {
  position: relative;
  padding: 10px 14px 12px;
  border: none;
  background: transparent;
  color: var(--muted);
  font: 500 13px/1 var(--sans);
  letter-spacing: -0.005em;
  cursor: pointer;
  transition: color 0.12s ease;
  margin-bottom: -1px; /* overlap the tabs border so the underline sits on it */
}
.tab:hover { color: var(--text-2); }
.tab.active { color: var(--text); }
.tab.active::after {
  content: "";
  position: absolute;
  left: 10px; right: 10px; bottom: -1px;
  height: 2px;
  background: var(--text);
  border-radius: 2px 2px 0 0;
}
.tab-count {
  display: inline-block;
  margin-left: 8px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--line-strong);
  color: var(--text-2);
  font: 600 10px/1.5 var(--mono);
  letter-spacing: 0;
  vertical-align: middle;
}
.tab.active .tab-count {
  background: var(--green-bg);
  color: var(--green);
}
.tab-panel { display: none; }
.tab-panel.active { display: block; }

/* ─── Stats strip ─── */
.stats {
  display: flex;
  gap: 8px;
  margin-bottom: 28px;
  flex-wrap: wrap;
}
.stat {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 12px 16px;
  min-width: 110px;
}
.stat .v {
  font: 600 22px/1 var(--sans);
  letter-spacing: -0.02em;
  color: var(--text);
}
.stat .k {
  font: 500 10px/1.4 var(--sans);
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.08em;
  margin-top: 6px;
}

/* ─── Sections ─── */
.section { margin-bottom: 36px; }
.section h2 {
  font: 600 12px/1.4 var(--sans);
  color: var(--text-2);
  letter-spacing: 0.02em;
  text-transform: uppercase;
  margin: 0 0 14px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--line);
}
.section h2 .count {
  color: var(--muted);
  font: 500 11px/1 var(--mono);
  letter-spacing: 0;
  margin-left: 8px;
  text-transform: none;
}

/* ─── Awaiting cards (Decisions tab) ─── */
.card {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 16px 18px;
  margin-bottom: 10px;
  transition: border-color 0.12s ease, background 0.12s ease;
}
.card:hover { border-color: var(--line-strong); }
.card.t1 { box-shadow: inset 3px 0 0 0 var(--green); }
.card.t2 { box-shadow: inset 3px 0 0 0 var(--amber); }
.card.t3 { box-shadow: inset 3px 0 0 0 var(--red); }
.pills { display: flex; gap: 6px; align-items: center; margin-bottom: 10px; flex-wrap: wrap; }
.action { font: 500 14px/1.45 var(--sans); margin: 0 0 6px; color: var(--text); letter-spacing: -0.005em; }
.reason { color: var(--text-2); font-size: 12px; line-height: 1.6; }
.alts { font: 11px/1.5 var(--sans); color: var(--muted); margin-top: 10px; }
.strat-ctx { white-space: pre-wrap; font: 11px/1.6 var(--mono); color: var(--text-2);
  background: rgba(255,255,255,0.03); border-radius: 6px; padding: 8px 10px;
  margin-top: 10px; max-height: 220px; overflow: auto; }
.strat-ctx .strat-ctx-h { display: block; font: 10px/1.4 var(--sans); text-transform: uppercase;
  letter-spacing: 0.06em; color: var(--muted); margin-bottom: 6px; }
.alts code { background: rgba(255,255,255,0.04); padding: 2px 6px; border-radius: 4px; font: 10px/1 var(--mono); color: var(--text-2); }

/* ─── Generic pill ─── */
.pill {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--line-strong);
  color: var(--text-2);
  font: 600 10px/1.4 var(--mono);
  letter-spacing: 0.04em;
  text-transform: uppercase;
  white-space: nowrap;
  vertical-align: middle;
}
.pill.t0 { background: var(--blue-bg);  color: var(--blue); }
.pill.t1 { background: var(--green-bg); color: var(--green); }
.pill.t2 { background: var(--amber-bg); color: var(--amber); }
.pill.t3 { background: var(--red-bg);   color: var(--red); }
.pill.scope { background: transparent; color: var(--muted); border: 1px solid var(--line); }
.pill.held { background: rgba(233,107,233,0.12); color: var(--pink); }
.pill.p0 { background: var(--red-bg);   color: var(--red); }
.pill.p1 { background: var(--amber-bg); color: var(--amber); }
.pill.p2 { background: var(--blue-bg);  color: var(--blue); }
.pill.p3 { background: transparent; color: var(--muted); border: 1px solid var(--line); }
.pill.p4 { background: transparent; color: var(--muted-2); border: 1px solid var(--line); }
.pill.done { background: var(--green-bg); color: var(--green); }
.pill.status-open        { background: transparent; color: var(--muted); border: 1px solid var(--line); }
.pill.status-in-progress { background: var(--blue-bg); color: var(--blue); }
.pill.status-blocked     { background: rgba(233,107,233,0.12); color: var(--pink); }
.pill.status-done        { background: var(--green-bg); color: var(--green); }
.pill.status-deferred    { background: transparent; color: var(--muted); border: 1px solid var(--line); text-decoration: line-through; }
.pill.status-stale       { background: transparent; color: var(--muted); border: 1px dashed var(--line); }
.pill.auto-dispatch { background: var(--amber-bg); color: var(--amber); }

/* ─── Verdict pills (Workspaces tab) — icon + soft glow ─── */
.verdict-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px 3px 8px;
  border-radius: 999px;
  font: 600 10px/1.4 var(--mono);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  white-space: nowrap;
}
.verdict-pill .vp-icon {
  font-size: 9px;
  line-height: 1;
  display: inline-flex;
  align-items: center;
  margin-right: 1px;
}
.verdict-active {
  background: var(--blue-bg);
  color: var(--blue);
  box-shadow: 0 0 0 1px rgba(107,190,240,0.18), 0 0 12px -2px var(--blue-glow);
}
.verdict-merge {
  background: var(--green-bg);
  color: var(--green);
  box-shadow: 0 0 0 1px rgba(95,217,122,0.18), 0 0 12px -2px var(--green-glow);
}
.verdict-cleanup {
  background: var(--purple-bg);
  color: var(--purple);
  box-shadow: 0 0 0 1px rgba(176,107,240,0.20), 0 0 12px -2px var(--purple-glow);
}
.verdict-stranded {
  background: var(--amber-bg);
  color: var(--amber);
  box-shadow: 0 0 0 1px rgba(240,179,48,0.18), 0 0 12px -2px var(--amber-glow);
}
.verdict-user {
  background: var(--red-bg);
  color: var(--red);
  box-shadow: 0 0 0 1px rgba(233,107,107,0.18), 0 0 12px -2px var(--red-glow);
}
.verdict-unknown {
  background: rgba(255,255,255,0.04);
  color: var(--muted);
}

/* ─── Workspaces tab — divided list, not boxed rows ─── */
.backoff-section {
  margin-bottom: 14px;
  padding: 10px 12px 4px;
  background: rgba(255, 184, 108, 0.04);
  border: 1px solid rgba(255, 184, 108, 0.16);
  border-radius: 4px;
}
.backoff-section-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  font-size: 12px;
}
.backoff-label {
  font-weight: 600;
  color: rgba(255, 184, 108, 0.95);
  letter-spacing: 0.02em;
}
.backoff-hint {
  margin-left: auto;
  font-size: 11px;
  opacity: 0.7;
  color: var(--muted);
}
.backoff-hint code {
  background: rgba(255,255,255,0.06);
  padding: 1px 4px;
  border-radius: 2px;
  font-family: 'Geist Mono', 'SF Mono', monospace;
}
.backoff-card {
  padding: 8px 0;
  border-top: 1px dashed rgba(255, 184, 108, 0.14);
}
.backoff-card:first-of-type { border-top: none; }
.backoff-card-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}
.backoff-card-reason {
  margin-top: 4px;
  margin-left: 2px;
  font-size: 12px;
  color: var(--muted);
  font-style: italic;
}
.backoff-since {
  margin-left: auto;
  font-size: 11px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.ws-list {
  border-top: 1px solid var(--line);
}
.ws-row {
  padding: 14px 4px 16px;
  border-bottom: 1px solid var(--line);
  transition: background 0.12s ease;
}
.ws-row:hover { background: var(--hover); }
.ws-row-head {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin-bottom: 8px;
}
.ws-row-head .ws-title {
  flex: 1 1 220px;
  min-width: 180px;
}
.ws-row-head .ws-age { margin-left: auto; }
/* status dot — pulsing green when working, dim when idle */
.status-dot {
  width: 7px; height: 7px; border-radius: 50%;
  flex-shrink: 0; display: inline-block;
}
.status-dot.working {
  background: var(--green);
  box-shadow: 0 0 0 0 rgba(95,217,122,0.5);
  animation: pulse-dot 1.6s ease-in-out infinite;
}
.status-dot.idle    { background: var(--muted); opacity: 0.4; }
.status-dot.unknown { background: transparent; border: 1px solid var(--line-strong); }
@keyframes pulse-dot {
  0%, 100% { box-shadow: 0 0 0 0 rgba(95,217,122,0.45); }
  50%      { box-shadow: 0 0 0 4px rgba(95,217,122,0);   }
}
/* category chip */
.ws-cat {
  display: inline-block;
  padding: 2px 7px;
  border-radius: 4px;
  font: 500 9.5px/1.4 var(--mono);
  text-transform: uppercase;
  letter-spacing: 0.08em;
  background: rgba(255,255,255,0.04);
  color: var(--text-2);
  border: 1px solid var(--line);
}
.category-auto     { color: var(--amber);  background: var(--amber-bg);  border-color: rgba(240,179,48,0.18); }
.category-resumed  { color: var(--purple); background: var(--purple-bg); border-color: rgba(176,107,240,0.20); }
.category-deflake  { color: var(--blue);   background: var(--blue-bg);   border-color: rgba(107,190,240,0.18); }
.category-audit    { color: #f0b3d5;       background: rgba(240,179,213,0.08); border-color: rgba(240,179,213,0.18); }
.category-arch     { color: #6be0c8;       background: rgba(107,224,200,0.08); border-color: rgba(107,224,200,0.18); }
.category-internal { color: var(--muted); }
/* PR chip group */
.ws-pr-chips { display: inline-flex; gap: 4px; }
.ws-pr-chip {
  font: 500 10px/1.2 var(--mono);
  padding: 2px 7px;
  border-radius: 4px;
  background: rgba(107,190,240,0.08);
  color: var(--blue);
  border: 1px solid rgba(107,190,240,0.16);
}
/* live-age chip — last turn age (separate from summary age) */
.ws-live-age {
  font: 500 10px/1.2 var(--mono);
  padding: 2px 7px;
  border-radius: 4px;
  background: rgba(255,255,255,0.04);
  border: 1px solid var(--line);
  font-variant-numeric: tabular-nums;
  letter-spacing: 0;
}
.ws-live-age.fresh { color: var(--green); background: var(--green-bg); border-color: rgba(95,217,122,0.18); }
.ws-live-age.warm  { color: var(--amber); background: var(--amber-bg); border-color: rgba(240,179,48,0.18); }
.ws-live-age.cold  { color: var(--muted); }
/* faint left border on row tinted to verdict */
.ws-row { position: relative; }
.ws-row::before {
  content: ""; position: absolute; left: -8px; top: 14px; bottom: 16px;
  width: 2px; border-radius: 1px; opacity: 0;
  transition: opacity 0.18s ease;
}
.ws-row.verdict-active-row::before   { background: var(--blue);   opacity: 0.5; }
.ws-row.verdict-merge-row::before    { background: var(--green);  opacity: 0.6; }
.ws-row.verdict-cleanup-row::before  { background: var(--purple); opacity: 0.55; }
.ws-row.verdict-stranded-row::before { background: var(--amber);  opacity: 0.6; }
.ws-row.verdict-user-row::before     { background: var(--red);    opacity: 0.6; }
.ws-row.verdict-unknown-row::before  { background: var(--muted);  opacity: 0.18; }
.ws-row:hover::before { opacity: 0.85; }
.ws-ref-btn {
  background: transparent;
  border: 1px solid var(--line);
  border-radius: 6px;
  color: var(--text-2);
  font: 500 11px/1 var(--mono);
  letter-spacing: 0;
  padding: 5px 10px;
  cursor: pointer;
  transition: border-color 0.12s ease, color 0.12s ease, background 0.12s ease;
}
.ws-ref-btn:hover {
  border-color: var(--line-strong);
  color: var(--text);
  background: rgba(255,255,255,0.03);
}
.ws-ref-btn.busy { opacity: 0.5; }
.ws-ref-btn.ok   { background: var(--green-bg); color: var(--green); border-color: rgba(95,217,122,0.25); }
.ws-ref-btn.err  { background: var(--red-bg); color: var(--red); border-color: rgba(233,107,107,0.25); }
.ws-title {
  font: 500 13px/1.4 var(--sans);
  color: var(--text);
  letter-spacing: -0.005em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ws-age {
  font: 500 11px/1 var(--mono);
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  text-align: right;
  min-width: 36px;
}
.ws-age.stale { color: var(--amber); }
.ws-summary {
  color: var(--text-2);
  font: 13px/1.55 var(--sans);
  padding-left: 4px;
  margin-top: 6px;
  opacity: 0.86;
}
/* NOW line — agent's most recent narrative text */
.ws-now {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 11px;
  margin: 8px 0 0 4px;
  border-radius: 6px;
  background: rgba(255,255,255,0.03);
  border: 1px solid var(--line);
}
.ws-now-label {
  font: 600 9px/1.4 var(--mono);
  letter-spacing: 0.14em;
  color: var(--muted);
  padding: 2px 7px;
  border-radius: 3px;
  background: rgba(255,255,255,0.05);
  flex-shrink: 0;
  margin-top: 1px;
}
.ws-now-text {
  font: 12px/1.5 var(--sans);
  color: var(--text);
  flex: 1;
  opacity: 0.88;
}
.ws-now.now-empty {
  background: transparent;
  border-style: dashed;
}
.ws-now.now-empty .ws-now-text { color: var(--muted); font-style: italic; opacity: 0.7; }

/* NEXT line — Observer's prediction (forward-looking, not a fact) */
.ws-next {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 11px;
  margin: 6px 0 0 4px;
  border-radius: 6px;
  background: transparent;
  border: 1px dashed var(--line);
  position: relative;
}
.ws-next::before {
  content: "→";
  position: absolute;
  left: -14px;
  top: 8px;
  color: var(--muted);
  font-size: 12px;
  opacity: 0.45;
}
.ws-next-label {
  font: 600 9px/1.4 var(--mono);
  letter-spacing: 0.14em;
  color: var(--muted);
  padding: 2px 7px;
  border-radius: 3px;
  background: rgba(255,255,255,0.04);
  flex-shrink: 0;
  margin-top: 1px;
  opacity: 0.75;
}
.ws-next-text {
  font: 12px/1.5 var(--sans);
  color: var(--text-2);
  flex: 1;
  opacity: 0.78;
  font-style: italic;
}
.ws-next.next-empty .ws-next-text { color: var(--muted); opacity: 0.5; }

/* ─── Generic feed (used by Decisions, sessions, TODOs) ─── */
.feed {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 10px;
  overflow: hidden;
}
.row {
  padding: 11px 16px;
  border-bottom: 1px solid var(--line);
  display: grid;
  grid-template-columns: 78px max-content minmax(0,1fr) 240px;
  gap: 14px;
  align-items: center;
  font-size: 12px;
  min-height: 36px;
  transition: background 0.12s ease;
}
.row:last-child { border-bottom: none; }
.row:hover { background: var(--hover); }
.row .ts {
  color: var(--muted);
  font: 500 11px/1.3 var(--mono);
  font-variant-numeric: tabular-nums;
  letter-spacing: 0;
}
.row .action-text {
  color: var(--text-2);
  white-space: normal;
  overflow: hidden;
  min-width: 0;
  line-height: 1.5;
  word-break: break-word;
}
.row .outcome {
  color: var(--muted);
  font: 500 10px/1.4 var(--mono);
  text-align: right;
  white-space: normal;
  overflow: hidden;
  min-width: 0;
  word-break: break-word;
}
.age {
  color: var(--muted);
  margin-left: auto;
  font: 500 11px/1 var(--mono);
  font-variant-numeric: tabular-nums;
}
.age.stale { color: var(--amber); }

/* ─── Decision rows ─── */
.row.decision {
  grid-template-columns: 78px max-content max-content 16px minmax(0,1fr) 56px;
  gap: 12px;
}
.row.decision .kind {
  font: 600 10px/1.4 var(--mono);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--text-2);
}
.row.decision .kind-dispatch       { color: var(--blue); }
.row.decision .kind-status-flip    { color: var(--green); }
.row.decision .kind-cleanup        { color: var(--green); }
.row.decision .kind-close-workspace{ color: var(--green); }
.row.decision .kind-merge-pr       { color: var(--purple); }
.row.decision .kind-nudge          { color: var(--amber); }
.row.decision .kind-emit-card      { color: var(--muted); }
.row.decision .kind-purge-awaiting { color: var(--muted); }
.row.decision .scope {
  color: var(--muted);
  font: 500 11px/1.3 var(--mono);
}
.row.decision .outcome-glyph {
  font-size: 13px;
  text-align: center;
  line-height: 1;
}
.row.decision.outcome-ok   .outcome-glyph { color: var(--green); }
.row.decision.outcome-fail .outcome-glyph { color: var(--red); }
.row.decision.outcome-skip .outcome-glyph { color: var(--muted); }
.row.decision.outcome-fail { background: rgba(233,107,107,0.04); }
.row.decision .evidence {
  color: var(--text-2);
  font-size: 12px;
  line-height: 1.5;
  word-break: break-word;
}
.row.decision .evidence .lesson { color: var(--purple); font-size: 10px; margin-left: 6px; }
.row.decision .pulse {
  color: var(--muted);
  font: 500 10px/1 var(--mono);
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.row.kind-event { opacity: 0.55; }

/* ─── TODO rows ─── */
.row.todo-row { display: block; padding: 12px 16px; }
.row.todo-row .todo-row-main {
  display: grid;
  grid-template-columns: max-content max-content minmax(0,1fr) 200px;
  gap: 12px;
  align-items: baseline;
}
.row.todo-row .action-text { font: 13px/1.5 var(--sans); color: var(--text); }
.row.todo-row .todo-id {
  color: var(--muted);
  font: 500 11px/1.3 var(--mono);
  font-variant-numeric: tabular-nums;
  letter-spacing: 0;
  user-select: all;
  cursor: text;
}
.row.todo-row .todo-tools {
  display: flex;
  gap: 6px;
  margin-top: 8px;
  flex-wrap: wrap;
  align-items: center;
}
.row.todo-row .todo-context { display: flex; gap: 6px; margin-top: 8px; }
.row.todo-row .todo-context[hidden] { display: none; }
.row.todo-row .td-context-text {
  flex: 1;
  background: var(--bg);
  color: var(--text);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 8px 10px;
  font: 12px/1.5 var(--sans);
  resize: vertical;
  min-height: 60px;
}
.row.todo-row .td-context-text:focus { outline: none; border-color: var(--line-strong); }

/* ─── Tool buttons ─── */
.tool-btn {
  background: transparent;
  color: var(--muted);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 4px 9px;
  font: 500 10px/1.3 var(--mono);
  letter-spacing: 0.02em;
  cursor: pointer;
  transition: color 0.12s ease, background 0.12s ease, border-color 0.12s ease;
}
.tool-btn:hover { color: var(--text); border-color: var(--line-strong); background: rgba(255,255,255,0.03); }
.tool-btn.busy { opacity: 0.5; }
.tool-btn.ok   { background: var(--green-bg); color: var(--green); border-color: rgba(95,217,122,0.25); }
.tool-btn.err  { background: var(--red-bg);   color: var(--red);   border-color: rgba(233,107,107,0.25); }
.tool-label {
  color: var(--muted);
  font: 500 10px/1 var(--mono);
  letter-spacing: 0.02em;
  padding: 3px 4px 3px 0;
  align-self: center;
}
.tool-spacer { flex: 0 0 8px; }
.tool-btn.td-set { padding: 4px 11px; }
.tool-btn.td-set-true.active  { background: var(--amber-bg); color: var(--amber); border-color: rgba(240,179,48,0.30); }
.tool-btn.td-set-false.active { background: rgba(255,255,255,0.05); color: var(--text-2); border-color: var(--line-strong); }
.tool-btn.td-set-null.active  { background: var(--blue-bg); color: var(--blue); border-color: rgba(107,190,240,0.30); }
.tool-btn.td-set:not(.active) { opacity: 0.5; }
.tool-btn.td-dispatch { color: var(--purple); border-color: rgba(176,107,240,0.20); }
.tool-btn.td-dispatch:hover { background: var(--purple-bg); color: var(--purple); border-color: rgba(176,107,240,0.35); }
.tool-btn.td-remove { color: var(--red); border-color: rgba(233,107,107,0.18); opacity: 0.7; }
.tool-btn.td-remove:hover { background: var(--red-bg); color: var(--red); opacity: 1; border-color: rgba(233,107,107,0.30); }

/* ─── Empty state ─── */
.empty {
  color: var(--muted);
  font-style: italic;
  padding: 18px 20px;
  text-align: center;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 10px;
}
.muted { color: var(--muted); padding: 18px 4px; }

/* ─── Awaiting-card buttons ─── */
.buttons { margin-top: 12px; display: flex; gap: 6px; flex-wrap: wrap; }
.btn {
  background: rgba(255,255,255,0.05);
  color: var(--text);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 6px 12px;
  font: 500 11px/1.2 var(--mono);
  letter-spacing: 0.02em;
  cursor: pointer;
  transition: background 0.12s ease, border-color 0.12s ease;
}
.btn:hover { background: rgba(255,255,255,0.08); border-color: var(--line-strong); }
.btn.busy { opacity: 0.5; }
.btn.ok  { background: var(--green-bg); color: var(--green); border-color: rgba(95,217,122,0.25); }
.btn.err { background: var(--red-bg);   color: var(--red);   border-color: rgba(233,107,107,0.25); }

.alt-link { color: var(--blue); text-decoration: none; font: 500 10px/1 var(--mono); margin-left: 8px; }
.alt-link:hover { text-decoration: underline; }

.footer {
  margin-top: 40px;
  padding-top: 16px;
  border-top: 1px solid var(--line);
  color: var(--muted-2);
  font: 10px/1.6 var(--mono);
  letter-spacing: 0;
}

/* ─── Fleet tab — kanban board ─── */
.fleet-board {
  display: flex;
  gap: 14px;
  align-items: flex-start;
  overflow-x: auto;
  padding-bottom: 8px;
}
.fleet-col {
  flex: 1 1 0;
  min-width: 240px;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 12px 12px 14px;
}
.fleet-col-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 2px;
}
.fleet-col-label {
  font: 600 11px/1.4 var(--sans);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--text-2);
}
.fleet-col-count {
  margin-left: auto;
  font: 600 10px/1.5 var(--mono);
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--line-strong);
  color: var(--text-2);
}
.fleet-col-sub {
  font: 10px/1.4 var(--sans);
  color: var(--muted);
  letter-spacing: 0.02em;
  margin-bottom: 12px;
}
/* Column accents — match the verdict palette used on the Workspaces tab. */
.fleet-col-active   .fleet-col-label { color: var(--blue); }
.fleet-col-active   .fleet-col-count { background: var(--blue-bg);  color: var(--blue); }
.fleet-col-needs_you .fleet-col-label { color: var(--red); }
.fleet-col-needs_you .fleet-col-count { background: var(--red-bg);   color: var(--red); }
.fleet-col-stranded .fleet-col-label { color: var(--amber); }
.fleet-col-stranded .fleet-col-count { background: var(--amber-bg); color: var(--amber); }
.fleet-col-done     .fleet-col-label { color: var(--green); }
.fleet-col-done     .fleet-col-count { background: var(--green-bg); color: var(--green); }
.fleet-col-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.fleet-card {
  background: var(--panel-2);
  border: 1px solid var(--line);
  border-left: 3px solid #888;
  border-radius: 8px;
  padding: 10px 11px;
  transition: border-color 0.12s ease, background 0.12s ease;
}
.fleet-card:hover { border-color: var(--line-strong); background: var(--hover); }
/* NEEDS YOU cards get a subtle warm highlight so they stand out. */
.fleet-card-needs_you {
  background: rgba(233,107,107,0.06);
}
.fleet-card-needs_you:hover { background: rgba(233,107,107,0.09); }
.fleet-card-title {
  font: 500 12.5px/1.4 var(--sans);
  color: var(--text);
  letter-spacing: -0.005em;
  margin-bottom: 5px;
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.fleet-card-what {
  font: 11.5px/1.5 var(--sans);
  color: var(--text-2);
  opacity: 0.82;
  margin-bottom: 6px;
}
.fleet-card-action {
  font: 11px/1.5 var(--sans);
  color: var(--text-2);
  background: rgba(255,255,255,0.03);
  border: 1px solid var(--line);
  border-radius: 5px;
  padding: 6px 8px;
  margin-bottom: 6px;
}
.fleet-card-ref {
  font: 500 10px/1.3 var(--mono);
  color: var(--muted);
  letter-spacing: 0;
}
.fleet-col-empty {
  font: 12px/1.5 var(--sans);
  font-style: italic;
  color: var(--muted);
  text-align: center;
  padding: 18px 8px;
  border: 1px dashed var(--line);
  border-radius: 8px;
}
.fleet-unavailable {
  color: var(--muted);
  font-style: italic;
  padding: 18px 20px;
  text-align: center;
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 10px;
}

/* ─── Brief tab (Keel M3) ─── */
.brief-trend .v { display: flex; align-items: flex-end; gap: 10px; }
.brief-spark { color: var(--blue); opacity: 0.85; margin-bottom: 2px; }
.digest-group {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 10px;
  margin-bottom: 8px;
  overflow: hidden;
}
.digest-group summary {
  cursor: pointer;
  padding: 10px 16px;
  font: 500 12px/1.4 var(--sans);
  color: var(--text-2);
  list-style: none;
}
.digest-group summary::-webkit-details-marker { display: none; }
.digest-group summary .count {
  color: var(--muted);
  font: 500 11px/1 var(--mono);
  margin-left: 8px;
}
.digest-group[open] summary { border-bottom: 1px solid var(--line); }
.digest-group .feed { border: none; border-radius: 0; }
.brief-health-chips { display: flex; gap: 6px; flex-wrap: wrap; }
.card.brief-dec { border-left: 2px solid var(--line-strong); }

/* ─── Connections panel (Keel M5: optional connector tri-state) ─── */
.conn-list { display: flex; flex-direction: column; gap: 1px; margin-top: 10px;
  border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }
.conn-row { display: flex; align-items: center; gap: 10px; padding: 10px 12px;
  background: var(--panel); }
.conn-row:hover { background: var(--hover); }
.conn-dot { width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto;
  background: var(--muted-2); }
.conn-dot.ok { background: var(--green); box-shadow: 0 0 6px var(--green-glow); }
.conn-dot.attention { background: var(--amber); box-shadow: 0 0 6px var(--amber-glow); }
.conn-dot.available { background: var(--muted-2); }
.conn-name { font-weight: 600; color: var(--text); min-width: 150px; }
.conn-state { font: 500 11px/1 var(--mono); padding: 2px 7px; border-radius: 5px;
  border: 1px solid var(--line); color: var(--muted); }
.conn-state.ok { color: var(--green); background: var(--green-bg);
  border-color: var(--green-glow); }
.conn-state.attention { color: var(--amber); background: var(--amber-bg);
  border-color: var(--amber-glow); }
.conn-state.available { color: var(--muted); }
.conn-detail { color: var(--text-2); font-size: 12px; margin-left: auto;
  text-align: right; font-family: var(--mono); }

/* ─── Work-receipt quality badge (DONE column) ─── */
.receipt-badge {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin: 4px 0 6px;
  font: 500 10px/1.4 var(--mono);
}
.receipt-dot {
  width: 8px; height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
  display: inline-block;
}
.receipt-dot.green  { background: var(--green); box-shadow: 0 0 5px var(--green-glow); }
.receipt-dot.yellow { background: var(--amber); box-shadow: 0 0 5px var(--amber-glow); }
.receipt-dot.red    { background: var(--red);   box-shadow: 0 0 5px var(--red-glow); }
.receipt-dot.grey   { background: transparent; border: 1px solid var(--line-strong); }
.receipt-none .receipt-label { color: var(--muted-2); font-style: italic; }
.receipt-pr {
  color: var(--blue);
  text-decoration: none;
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(107,190,240,0.08);
  border: 1px solid rgba(107,190,240,0.16);
}
.receipt-pr:hover { text-decoration: underline; }
.receipt-rev.approved { color: var(--green); }
.receipt-rev.pending  { color: var(--amber); }
.receipt-ci.ci-green  { color: var(--green); }
.receipt-ci.ci-red    { color: var(--red); }

/* ─── Brief tab: editorial layout (Keel M7 narrator) ─── */
.brief-eyebrow { font: 500 10px/1.5 var(--mono); letter-spacing: 0.14em;
  text-transform: uppercase; color: var(--amber); margin-bottom: 6px; }
.brief-hello { font: 600 26px/1.1 var(--sans); letter-spacing: -0.02em;
  color: var(--text); margin: 0 0 8px; }
.brief-summary { font: 400 15px/1.55 var(--sans); color: var(--text);
  max-width: 74ch; margin: 0 0 4px; }
.brief-summary .voice-tag { font: 500 9px/1 var(--mono); letter-spacing: 0.08em;
  text-transform: uppercase; color: var(--muted-2); border: 1px solid var(--line);
  border-radius: 4px; padding: 2px 6px; margin-left: 8px; vertical-align: middle; }
.brief-summary.template-voice { color: var(--text-2); }
.review-topic { min-width: 0; overflow-wrap: anywhere; padding: 16px;
  border: 1px solid var(--line); border-radius: 10px; margin-bottom: 12px; }
.review-topic h3 { margin: 0 0 8px; font: 600 16px/1.4 var(--sans); }
.review-topic > .drec::before { content: none; }
.notification-history > summary, .notification-chunk > summary, .more-review-topics > summary {
  cursor: pointer; color: var(--text-2); padding: 8px 0; }
.review-topic .dbody { min-width: 0; }
@media (max-width: 600px) {
  .review-topic .drow { grid-template-columns: 20px minmax(0, 1fr); gap: 8px; padding: 10px; }
  .review-topic .urg { grid-column: 2; justify-self: start; }
}

/* Decide — numbered, ranked rows */
.drow { display: grid; grid-template-columns: 30px 1fr auto; gap: 14px;
  align-items: start; background: var(--panel); border: 1px solid var(--line);
  border-radius: 10px; padding: 14px 16px; margin-bottom: 10px;
  transition: border-color 0.12s ease; }
.drow:hover { border-color: var(--line-strong); }
.drow.lane-escalate { box-shadow: inset 3px 0 0 0 var(--red); }
.drow.lane-staged   { box-shadow: inset 3px 0 0 0 var(--amber); }
.drow.lane-digest   { box-shadow: inset 3px 0 0 0 var(--muted-2); }
.dn { font: 700 20px/1.1 var(--sans); color: var(--amber); text-align: center; }
.dtitle { font: 600 14.5px/1.4 var(--sans); color: var(--text);
  letter-spacing: -0.005em; margin-bottom: 3px; }
.dmeta { font: 400 10.5px/1.4 var(--mono); color: var(--muted); margin-bottom: 6px; }
.ddesc { color: var(--text-2); font-size: 12px; line-height: 1.6; max-width: 74ch; }
.drec { margin-top: 8px; font: 500 12.5px/1.5 var(--sans); color: var(--green); }
.drec::before { content: "recommended → "; font: 500 9.5px/1 var(--mono);
  letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); }
.dbtns { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 10px; }
.urg { font: 700 9.5px/1 var(--mono); letter-spacing: 0.04em; text-transform: uppercase;
  border: 1px solid currentColor; border-radius: 4px; padding: 3px 7px; white-space: nowrap; }
.urg.u1 { color: var(--red); } .urg.u2 { color: var(--amber); } .urg.u3 { color: var(--muted); }

/* Receipts — checkmark rows with an evidence line */
.rrow { display: grid; grid-template-columns: 22px 1fr; gap: 12px;
  padding: 11px 16px; border-bottom: 1px solid var(--line); }
.rrow:last-child { border-bottom: none; }
.rmark { color: var(--green); font-weight: 700; font-size: 14px; }
.rtitle { font: 500 13px/1.45 var(--sans); color: var(--text); }
.rev { font: 400 10.5px/1.5 var(--mono); color: var(--muted); margin-top: 2px; }

/* Footer — contract line */
.brief-footer { margin-top: 28px; padding-top: 14px; border-top: 1px solid var(--line);
  font: 400 11px/1.6 var(--mono); color: var(--muted); }

.tabs { flex-wrap: wrap; }
.dashboard-header { display: flex; align-items: baseline; gap: 16px; flex-wrap: wrap; }
.dashboard-header h1 { margin: 0; }
.snapshot-status { color: var(--amber); font-size: 13px; margin: 14px 0; }
.snapshot-status[data-fresh="true"] { color: var(--text-2); }
.service-details { margin: 10px 0 22px; color: var(--muted); font-size: 12px; }
.service-details summary { cursor: pointer; }
.service-details .pulse-health { margin-top: 12px; }
.attention-intro { display: flex; justify-content: space-between; gap: 24px; margin: 28px 0 20px; }
.attention-intro h2 { font: 600 26px/1.2 var(--sans); text-transform: none; letter-spacing: -.025em; margin: 6px 0 10px; }
.attention-intro p { color: var(--text-2); font-size: 13px; margin: 6px 0; }
.attention-intro .attention-eyebrow { color: var(--blue); font-size: 11px; }
.attention-filter { display: grid; gap: 6px; align-self: center; color: var(--text-2); font-size: 12px; }
.attention-filter input { width: 220px; max-width: 100%; background: var(--panel); color: var(--text); border: 1px solid var(--line-strong); border-radius: 8px; padding: 10px 12px; font: inherit; }
.finish-prompt { padding: 18px 20px; margin: 0 0 24px; border: 1px solid rgba(240,179,48,.3); border-left: 3px solid var(--amber); border-radius: 10px; background: rgba(240,179,48,.045); }
.finish-prompt strong { font-size: 14px; }
.finish-prompt p { margin: 7px 0 0; font-size: 13px; color: var(--text-2); }
.attention-board { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); align-items: start; gap: 14px; }
.attention-lane { min-width: 0; padding: 12px; background: rgba(255,255,255,.018); border: 1px solid var(--line); border-radius: 12px; }
.attention-lane h2 { display: flex; align-items: baseline; justify-content: space-between; margin: 2px 0 4px; font: 600 15px/1.4 var(--sans); text-transform: none; letter-spacing: 0; }
.attention-count { font: 500 12px/1 var(--mono); color: var(--muted); }
.attention-hint { min-height: 34px; font-size: 11px; color: var(--muted); margin: 0 0 14px; }
.attention-card { min-width: 0; margin-bottom: 12px; padding: 14px; background: var(--panel); border: 1px solid var(--line-strong); border-radius: 10px; }
.attention-card:last-child { margin-bottom: 0; }
.attention-state { font-size: 10px; font-weight: 600; color: var(--amber); }
.lane-working .attention-state { color: var(--blue); }
.lane-ready .attention-state { color: var(--green); }
.lane-parked .attention-state { color: var(--muted); }
.attention-card h3 { font: 600 14px/1.4 var(--sans); margin: 8px 0; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; overflow-wrap: anywhere; }
.attention-next { font-size: 12px; line-height: 1.5; margin: 0 0 10px; color: var(--text-2); display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; overflow-wrap: anywhere; }
.attention-progress { color: var(--muted); font-size: 12px; line-height: 1.5; margin: 0 0 9px; }
.attention-progress:empty { display: none; }
.attention-source { display: block; margin-bottom: 4px; color: var(--muted); font-size: 10px; }
.attention-choices { font-size: 12px; line-height: 1.5; color: var(--amber); overflow-wrap: anywhere; }
.secondary-sessions { margin-top: 18px; border: 1px solid var(--line); padding: 16px; border-radius: 10px; }
.secondary-sessions > summary { cursor: pointer; color: var(--text-2); font-size: 13px; }
.secondary-sessions[open] > .attention-lane { margin-top: 14px; }
.secondary-sessions .attention-card { max-width: 750px; }
.secondary-count { color: var(--muted); margin-left: 8px; }
.session-question { border-left: 3px solid var(--amber); padding-left: 12px; font-size: 13px; overflow-wrap: anywhere; }
.session-question ul { padding-left: 20px; }
.resume-label { display: block; font-size: 12px; color: var(--muted); margin: 14px 0 8px; }
.resume-prompt { width: 100%; margin-top: 6px; padding: 10px; font: 12px/1.5 var(--sans); color: var(--text-2); background: var(--bg); border: 1px solid var(--line-strong); border-radius: 6px; resize: vertical; }
.copy-result { display: block; margin: 6px 0; font-size: 11px; color: var(--text-2); }
.attention-age { display: block; font-size: 10px; color: var(--muted); margin-bottom: 12px; }
.attention-context > summary, .attention-more > summary { cursor: pointer; color: var(--blue); font-size: 11px; padding: 4px 0; }
.attention-context[open] { padding-top: 10px; border-top: 1px solid var(--line); }
.attention-context dl { display: block; margin: 12px 0; font-size: 12px; line-height: 1.55; overflow-wrap: anywhere; }
.attention-context dt { color: var(--muted); margin-top: 12px; }
.attention-context dd { margin: 3px 0; white-space: pre-wrap; }
.attention-boundary { font-size: 10px; line-height: 1.5; color: var(--muted); }
.attention-card button:disabled { opacity: .45; cursor: not-allowed; }
.attention-actions { margin-top: 12px; }
.attention-more > .attention-card { margin-top: 12px; }
.attention-empty, .attention-footnote { color: var(--muted); font-size: 12px; }
.attention-footnote { margin: 24px 0; }
.attention-errors { color: var(--amber); font-size: 12px; margin-top: 18px; overflow-wrap: anywhere; }
.attention-card[hidden], .attention-lane[hidden], [hidden] { display: none !important; }
.attention-card:target { border-color: var(--amber); }
.todo-row:focus { outline: 2px solid var(--amber); outline-offset: 4px; }
button:focus-visible, summary:focus-visible, input:focus-visible, a:focus-visible { outline: 2px solid var(--blue); outline-offset: 3px; }
@media (max-width: 1100px) { .attention-board { grid-template-columns: repeat(2,minmax(0,1fr)); } }
@media (max-width: 620px) { .attention-board { grid-template-columns: 1fr; } .attention-intro { flex-direction: column; gap: 12px; } .attention-filter { align-self: stretch; } .attention-filter input { width: 100%; } .attention-hint { min-height: auto; } }

/* ─── Slack tab ─── */
.sf-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 10px; margin-bottom: 18px; }
.sf-head h2 { margin: 0; border: 0; padding: 0; }
.sf-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.sf-controls .meta { margin: 0; }
.sf-error { color: var(--amber); margin: 0 0 16px; }
.sf-lane { margin-bottom: 24px; }
.sf-lane h3 { font: 600 13px/1.4 var(--sans); margin: 0 0 2px; color: var(--text); }
.sf-lane h3 .count, .sf-more summary .count { color: var(--muted); font: 500 11px/1 var(--mono); margin-left: 6px; }
.sf-lane .meta, .sf-more .meta { margin: 0 0 8px; }
.sf-list { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
.sf-do .sf-list { border-left: 3px solid var(--green); }
.sf-promise .sf-list { border-left: 3px solid var(--pink); }
.sf-week .sf-list { border-left: 3px solid var(--blue); }
.sf-optional .sf-list { border-left: 3px solid var(--purple); }
.sf-row { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-top: 1px solid var(--line); }
.sf-row:first-child { border-top: 0; }
.sf-row:hover { background: var(--hover); }
.sf-link { flex: 1; min-width: 0; color: inherit; text-decoration: none; display: flex; flex-direction: column; gap: 2px; }
.sf-title { color: var(--text); overflow-wrap: anywhere; }
.sf-meta { color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
.sf-tag { font: 600 10px/1 var(--mono); color: var(--green); background: var(--green-bg); border-radius: 4px; padding: 2px 5px; margin-right: 6px; }
.sf-effort { flex: none; font: 500 10px/1 var(--mono); border-radius: 4px; padding: 3px 6px; color: var(--blue); background: var(--blue-bg); }
.sf-medium { color: var(--amber); background: var(--amber-bg); }
.sf-mark { flex: none; }
.sf-none { color: var(--muted); margin: 0; padding: 10px 14px; }
.sf-more { margin-bottom: 14px; }
.sf-more summary { cursor: pointer; color: var(--text-2); font: 600 13px/1.4 var(--sans); padding: 4px 0; }
.sf-more[data-context-key="sf-done"] .sf-title { text-decoration: line-through; opacity: 0.7; }
@media (max-width: 620px) { .sf-row { flex-wrap: wrap; } .sf-link { flex-basis: 100%; } }
"""

    js = r"""
// Every request that changes something goes through here, so each one carries the
// token the server asks for from a page opened as a local file. The token sits in
// a meta tag outside the part of the page a refresh swaps.
function assistantPost(url, init) {
  const token = document.querySelector('meta[name="assistant-api-token"]').content;
  return fetch(url, {...init, method: 'POST', headers: {...init.headers, 'X-Assistant-Token': token}});
}
function showTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('active', p.dataset.panel === name));
  if (window.location.hash !== '#' + name) {
    history.replaceState(null, '', '#' + name);
  }
  if (name === 'brief') pingBriefSeen();
}
  async function copySessionPrompt(button) {
    const context = button.closest('.attention-context');
    const prompt = context.querySelector('.resume-prompt');
    const status = context.querySelector('.copy-result');
    if (context.closest('.attention-card').dataset.expired) {
      status.textContent = 'This saved message is old. Check for an update before using it.';
      return;
    }
    try {
      await navigator.clipboard.writeText(prompt.value);
      status.textContent = 'Copied. Open your session and read the message before sending it.';
    } catch (error) {
      status.textContent = "Couldn't copy. Select the message and copy it yourself.";
      prompt.focus();
      prompt.select();
    }
  }
  function filterAttention(value) {
    const query = value.trim().toLowerCase();
    let count = 0;
    document.querySelectorAll('.attention-card').forEach(card => {
      card.hidden = !card.dataset.search.includes(query);
      if (!card.hidden) count++;
    });
    document.querySelectorAll('.attention-lane').forEach(lane => {
      const matches = lane.querySelectorAll('.attention-card:not([hidden])').length;
      lane.hidden = Boolean(query) && matches === 0;
      const secondary = lane.closest('.secondary-sessions');
      if (secondary) {
        secondary.hidden = Boolean(query) ? matches === 0 : lane.querySelectorAll('.attention-card').length === 0;
        if (query && matches) {
          if (!secondary.dataset.searchOpen) secondary.dataset.searchOpen = String(secondary.open);
          secondary.open = true;
        } else if (!query && secondary.dataset.searchOpen) {
          secondary.open = secondary.dataset.searchOpen === 'true';
          delete secondary.dataset.searchOpen;
        }
      }
      const more = lane.querySelector('.attention-more');
      if (more && query && matches) {
        if (!more.dataset.searchOpen) more.dataset.searchOpen = String(more.open);
        more.open = true;
      } else if (more && !query && more.dataset.searchOpen) {
        more.open = more.dataset.searchOpen === 'true';
        delete more.dataset.searchOpen;
      }
    });
    document.getElementById('attention-search-empty').hidden = count > 0 || !query;
  }
  function revealAttention(id) {
    const card = document.getElementById(id);
    if (!card) return;
    const search = document.getElementById('attention-search');
    search.value = '';
    filterAttention('');
    const more = card.closest('.attention-more');
    if (more) more.open = true;
    card.querySelector('.attention-context').open = true;
    card.scrollIntoView({block: 'start'});
  }
  function openPending(id) {
    showTab('todos');
    const row = [...document.querySelectorAll('.todo-row[data-task-id]')]
      .find(element => element.dataset.taskId === id);
    if (row) {
      row.focus({preventScroll: true});
      row.scrollIntoView({block: 'center'});
    }
  }
  function expireAttention(root, now, fresh) {
    const destination = root.querySelector('.attention-lane[data-lane="unknown"]');
    const reading = root.querySelector('.attention-context[open]')?.closest('.attention-card');
    const top = reading?.getBoundingClientRect().top;
    root.querySelectorAll('.attention-card').forEach(card => {
      const evidence = Number(card.dataset.evidenceAt);
      const age = evidence ? now - evidence : 0;
      if (card.dataset.expired || (fresh && (!evidence || (age >= 0 && age <= Number(root.dataset.freshSeconds))))) return;
      if (fresh && card.dataset.lane === 'parked') return;
      card.dataset.expired = 'true';
      card.querySelectorAll('.resume-copy').forEach(button => { button.disabled = true; });
      card.querySelector('.attention-state').textContent = 'Check for updates';
      card.querySelector('.attention-next').textContent = 'This information is old. Check for updates before continuing or closing.';
      card.querySelector('.attention-expiry').hidden = false;
      if (card.dataset.lane !== 'unknown') {
        card.classList.remove('lane-' + card.dataset.lane);
        card.classList.add('lane-unknown');
        card.dataset.lane = 'unknown';
        const secondary = destination.closest('.secondary-sessions');
        secondary.hidden = false;
        if (card.querySelector('details[open]')) secondary.open = true;
        if (destination.querySelectorAll(':scope > .attention-card').length >= Number(root.dataset.visibleCards)) {
          let more = destination.querySelector('.attention-more');
          if (!more) {
            more = document.createElement('details');
            more.className = 'attention-more';
            more.dataset.contextKey = 'more-unknown';
            more.innerHTML = '<summary>Show more</summary>';
            destination.append(more);
          }
          more.append(card);
          if (card.querySelector('details[open]')) more.open = true;
        } else {
          destination.append(card);
        }
      }
    });
    root.querySelectorAll('.attention-lane').forEach(lane => {
      const count = lane.querySelectorAll('.attention-card').length;
      lane.querySelector('.attention-count').textContent = count;
      const secondary = lane.closest('.secondary-sessions');
      if (secondary) {
        secondary.querySelector('.secondary-count').textContent = count;
        secondary.hidden = count === 0;
      }
      let empty = lane.querySelector('.attention-empty');
      if (!empty && count === 0) {
        empty = document.createElement('p');
        empty.className = 'attention-empty';
        empty.textContent = 'Nothing here.';
        lane.append(empty);
      }
      if (empty) empty.hidden = count > 0;
      const more = lane.querySelector('.attention-more');
      if (more) {
        const remaining = more.querySelectorAll('.attention-card').length;
        more.hidden = remaining === 0;
        more.querySelector('summary').textContent = 'Show ' + remaining + ' more';
      }
    });
    filterAttention(document.getElementById('attention-search').value);
    if (reading && top !== undefined) window.scrollBy(0, reading.getBoundingClientRect().top - top);
  }
  function updateFreshness() {
    const root = document.getElementById('dashboard-content');
    if (!root) return;
    const now = Date.now() / 1000;
    const requests = root.querySelector('#assistant-requests');
    const requestStamp = Number(requests?.dataset.generatedAt);
    if (requests && (!requestStamp || now < requestStamp
        || now - requestStamp > Number(root.dataset.freshSeconds))) {
      document.querySelector('[data-tab="decisions"]').textContent = 'Saved requests';
      document.getElementById('requests-heading').textContent = 'Saved requests';
      document.querySelector('#requests-stat .v').textContent = 'Unverified';
      document.querySelector('#requests-stat .k').textContent = 'Saved requests';
      document.getElementById('saved-requests-warning').hidden = false;
      requests.querySelectorAll('button[data-ws]').forEach(button => {
        button.replaceWith(document.createTextNode('Saved reference: ' + button.dataset.ws));
      });
    }
    const stamp = Number(root.dataset.snapshotAt);
    const age = stamp ? now - stamp : Infinity;
    const fresh = age >= 0 && age <= Number(root.dataset.freshSeconds);
    const status = document.getElementById('snapshot-status');
    status.dataset.fresh = String(fresh);
    status.textContent = stamp
      ? (fresh ? 'Sessions last checked ' : 'Session information is out of date. Last checked ')
        + new Date(stamp * 1000).toLocaleString()
        + (fresh ? '.' : '. Check for an update before acting.')
      : "Sessions haven't been checked yet. Check for an update before acting.";
    const scope = document.querySelector('.session-scope');
    const workspaceCount = scope.dataset.workspaceCount;
    document.querySelector('[data-tab="overview"] .tab-count').textContent = fresh ? workspaceCount : '?';
    scope.textContent = fresh
      ? workspaceCount + " cmux workspaces in the saved list. GitHub alerts aren't included."
      : "The current workspace count hasn't been checked. The saved list has " + workspaceCount
        + " workspaces. GitHub alerts aren't included.";
    const finishAt = Number(document.getElementById('finish-prompt')?.dataset.evidenceAt);
    const finishFresh = fresh && finishAt && now >= finishAt
      && now - finishAt <= Number(root.dataset.freshSeconds);
    document.getElementById('finish-current').hidden = !finishFresh;
    document.getElementById('finish-outdated').hidden = Boolean(finishFresh);
    expireAttention(root, now, fresh);
    const reading = document.querySelector('.tab-panel.active details[open], .service-details[open]');
    document.getElementById('refresh-note').textContent = reading
      ? 'Updates pause while you read. Reloading keeps your place.'
      : 'Checks for updates every 15 seconds.';
    root.querySelectorAll('.attention-card button[data-ws]').forEach(button => {
      button.disabled = !fresh || !button.dataset.workspaceId;
    });
    const health = root.querySelector('[data-pulse-at]');
    if (health) {
      const pulseAge = now - Number(health.dataset.pulseAt);
      health.classList.remove('pulse-ok', 'pulse-warn', 'pulse-bad');
      health.classList.add(pulseAge < 0 || pulseAge >= 1800 ? 'pulse-bad'
        : pulseAge < 600 ? 'pulse-ok' : 'pulse-warn');
      health.querySelector('.pulse-text').textContent = pulseAge < 0 ? 'Heartbeat time is in the future'
        : pulseAge < 600 ? 'Pulse healthy' : pulseAge < 1800 ? 'Pulse slow' : 'Pulse stale';
    }
  }
  let dashboardRefreshing = false;
  async function refreshDashboard(force = false, replace = false) {
    updateFreshness();
    if (dashboardRefreshing || location.protocol === 'file:') return false;
    if (!force && (document.querySelector('.tab-panel.active details[open], .service-details[open]')
        || document.activeElement?.matches('input,textarea,select'))) return false;
    dashboardRefreshing = true;
    try {
      const expanded = [...document.querySelectorAll('details[open][data-context-key]')]
        .map(element => element.dataset.contextKey);
      const scroll = window.scrollY;
      const focusedId = document.activeElement?.id;
      const focusedTab = document.activeElement?.dataset.tab;
      const focusedContext = document.activeElement?.tagName === 'SUMMARY'
        ? document.activeElement.parentElement.dataset.contextKey : null;
      const response = await fetch(location.pathname, {cache: 'no-store'});
      if (!response.ok) throw new Error('Dashboard returned ' + response.status);
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = page.getElementById('dashboard-content');
      const current = document.getElementById('dashboard-content');
      if (!incoming) throw new Error('Dashboard content is unavailable');
      if (replace || incoming.dataset.renderedAt !== current.dataset.renderedAt) {
        const query = document.getElementById('attention-search').value;
        if (incoming.querySelector('[data-brief-date]')?.dataset.briefDate
            !== current.querySelector('[data-brief-date]')?.dataset.briefDate) {
          briefSeenSent = false;
        }
        current.replaceWith(incoming);
        document.getElementById('attention-search').value = query;
        const wanted = (location.hash || '#overview').slice(1);
        showTab(document.querySelector(`.tab[data-tab="${CSS.escape(wanted)}"]`) ? wanted : 'overview');
        filterAttention(query);
        document.querySelectorAll('details[data-context-key]').forEach(element => {
          if (expanded.includes(element.dataset.contextKey)) element.open = true;
        });
        if (focusedId) document.getElementById(focusedId)?.focus({preventScroll: true});
        else if (focusedTab) [...document.querySelectorAll('.tab')]
          .find(element => element.dataset.tab === focusedTab)?.focus({preventScroll: true});
        else if (focusedContext) [...document.querySelectorAll('details[data-context-key]')]
          .find(element => element.dataset.contextKey === focusedContext)?.querySelector('summary')
          ?.focus({preventScroll: true});
        window.scrollTo({top: scroll, behavior: 'instant'});
      }
      document.getElementById('refresh-error').textContent = '';
      updateFreshness();
      if (document.querySelector('#slack-focus[data-running="true"]')) slackFocusPoll();
      return true;
    } catch (error) {
      document.getElementById('refresh-error').textContent = 'Refresh failed: ' + error.message;
      return false;
    } finally {
      dashboardRefreshing = false;
    }
  }
async function setMode(value) {
  const button = document.getElementById('mode-toggle');
  const status = document.getElementById('mode-status');
  button.disabled = true;
  status.textContent = 'Switching…';
  try {
    const response = await assistantPost('/mode?value=' + encodeURIComponent(value),
      {headers: {'X-Assistant-Human': '1'}});
    const message = await response.text();
    if (!response.ok) throw new Error(message);
    for (let waited = 0; dashboardRefreshing && waited < 10000; waited += 100) {
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    const refreshed = await refreshDashboard(true, true);
    if (refreshed && message === value) return;
    const fresh = document.getElementById('mode-toggle');
    fresh.textContent = value === 'pro' ? 'Turn Pro mode off' : 'Turn Pro mode on';
    fresh.setAttribute('onclick', `setMode('${value === 'pro' ? 'default' : 'pro'}')`);
    fresh.disabled = false;
    const box = fresh.closest('.mode-switch');
    box.dataset.mode = value;
    box.querySelector('strong').textContent = `Pro mode is ${value === 'pro' ? 'on' : 'off'}.`;
    document.getElementById('mode-status').textContent = refreshed ? message
      : `Switched to ${value}. Reload the page to see the change.`;
  } catch (error) {
    status.textContent = "Couldn't switch: " + error.message;
    button.disabled = false;
  }
}
// /brief/seen signal (Keel M3): viewing the Brief tab stamps the seen
// sidecar so the unseen-degradation pass knows the brief was looked at.
// Fired at most once per page load; failures (server down) are swallowed —
// the signal is best-effort by design. The URL is ABSOLUTE to the todo-server
// (127.0.0.1:9876, see serverUrl) when the page is a local file, so it reaches the server even when the dashboard is opened
// as a file:// page — a relative fetch resolves to file:///brief/seen and
// never arrives, silently arming the destructive unseen-TTL (F19).
// A page opened as a local file has no server of its own, so these two calls name it. Served over
// http, the same address that served the page is used, so a forwarded port works too.
function serverUrl(path) {
  return (location.protocol === 'file:' ? 'http://127.0.0.1:9876' : '') + path;
}
function showRefused() {
  document.getElementById('refresh-error').textContent =
    "Couldn't refresh. Reload this page, or open http://127.0.0.1:9876.";
}
async function briefRefresh() {
  const button = document.getElementById('brief-refresh');
  if (button) { button.disabled = true; button.textContent = 'Refreshing…'; }
  let refused = false;
  try {
    refused = !(await assistantPost(serverUrl('/brief/refresh'), {mode: 'cors'})).ok;
  } catch (e) { /* the next page update still rebuilds the brief */ }
  await refreshDashboard(true);
  if (refused) showRefused();
  const fresh = document.getElementById('brief-refresh');
  if (fresh) { fresh.disabled = false; fresh.textContent = 'Refresh now'; }
}
let briefSeenSent = false;
function pingBriefSeen() {
  if (briefSeenSent) return;
  const root = document.querySelector('[data-brief-date]');
  if (!root) return;
  briefSeenSent = true;
  try {
    assistantPost(serverUrl('/brief/seen?date=' + encodeURIComponent(root.dataset.briefDate)),
          {mode: 'cors'}).then(response => { if (!response.ok) showRefused(); }).catch(() => {});
  } catch (e) { /* best-effort — ignore */ }
}
window.addEventListener('DOMContentLoaded', () => {
  const initial = (window.location.hash || '#overview').replace('#', '');
  showTab(document.querySelector(`.tab[data-tab="${CSS.escape(initial)}"]`) ? initial : 'overview');
  updateFreshness();
  setInterval(refreshDashboard, 15000);
  if (document.querySelector('#slack-focus[data-running="true"]')) slackFocusPoll();
});
// Slack tab: the Refresh button starts a background pull through the
// todo-server, then polls its state every 2 seconds and reloads the page
// content when the pull ends. Done and Undo save a check-off the same way.
let slackFocusPolling = false;
function slackFocusPost(path, body) {
  return assistantPost(path, body === undefined ? {}
    : {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
}
function slackFocusShow(state, message) {
  const button = document.getElementById('sf-refresh');
  const status = document.getElementById('sf-status');
  if (!button || !status) return;
  button.disabled = Boolean(state.running);
  button.textContent = state.running ? 'Refreshing…' : 'Refresh from Slack';
  if (message) status.textContent = message;
  else if (state.running) status.textContent = 'Refreshing: ' + (state.phase || 'Starting') + '.';
}
async function slackFocusPoll() {
  if (slackFocusPolling) return;
  slackFocusPolling = true;
  try {
    let state;
    for (;;) {
      const response = await slackFocusPost('/slack-focus/status');
      if (!response.ok) throw new Error('the server returned ' + response.status);
      state = await response.json();
      if (!state.running) break;
      slackFocusShow(state);
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
    slackFocusShow(state, 'Loading the new list…');
    // The run records that it finished, then re-renders the page. Reload
    // briefly until the page is at least as new as the finish.
    const finished = Date.parse(state.finished || '') / 1000;
    for (let tries = 0; tries < 15; tries++) {
      await refreshDashboard(true);
      const rendered = Number(document.getElementById('dashboard-content').dataset.renderedAt);
      if (!(rendered < finished)) break;
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    const status = document.getElementById('sf-status');
    if (status.textContent === 'Loading the new list…') {
      status.textContent = state.ok === false
        ? "The refresh didn't finish: " + (state.error || 'unknown error')
        : 'Refresh finished. The list updates within a minute.';
    }
  } catch (error) {
    slackFocusShow({running: false}, "Couldn't check the refresh: " + error.message);
  } finally {
    slackFocusPolling = false;
  }
}
async function slackFocusRefresh() {
  slackFocusShow({running: true, phase: 'Starting'});
  try {
    const response = await slackFocusPost('/slack-focus/refresh');
    if (!response.ok) throw new Error('the server returned ' + response.status);
  } catch (error) {
    slackFocusShow({running: false}, "Couldn't start the refresh: " + error.message);
    return;
  }
  await slackFocusPoll();
}
async function slackFocusMark(button) {
  button.disabled = true;
  try {
    const path = button.dataset.done === 'true' ? '/slack-focus/done' : '/slack-focus/undone';
    const response = await slackFocusPost(path, {fp: button.dataset.fp});
    if (!response.ok) throw new Error(await response.text());
    button.textContent = 'Saved';
    await refreshDashboard(true);
  } catch (error) {
    button.disabled = false;
    button.textContent = "Couldn't save. Try again.";
  }
}

async function openWs(btn) {
  const requests = btn.closest('#assistant-requests');
  if (requests) {
    const stamp = Number(requests.dataset.generatedAt);
    const age = Date.now() / 1000 - stamp;
    const limit = Number(document.getElementById('dashboard-content').dataset.freshSeconds);
    if (!stamp || age < 0 || age > limit) {
      updateFreshness();
      return;
    }
  }
  const ws = btn.dataset.ws;
  const original = btn.dataset.original || btn.textContent;
  btn.dataset.original = original;
  btn.classList.add('busy');
  btn.textContent = 'opening…';
  try {
    const identity = btn.dataset.workspaceId
      ? '?workspace_id=' + encodeURIComponent(btn.dataset.workspaceId) : '';
    const r = await assistantPost('/focus/' + ws + identity, {});
    if (r.ok) {
      btn.classList.remove('busy');
      btn.classList.add('ok');
      btn.textContent = '✓ ' + ws;
      setTimeout(() => { btn.classList.remove('ok'); btn.textContent = original; }, 1500);
    } else {
      const t = await r.text();
      btn.classList.remove('busy');
      btn.classList.add('err');
      btn.textContent = '✗ ' + (t || 'failed');
      setTimeout(() => { btn.classList.remove('err'); btn.textContent = original; }, 2500);
    }
  } catch (e) {
    btn.classList.remove('busy');
    btn.classList.add('err');
    btn.textContent = '✗ ' + (e.message || 'no server');
    setTimeout(() => { btn.classList.remove('err'); btn.textContent = original; }, 2500);
  }
}

// Delegated click handler for Brief-tab decision buttons (Keel M3): one tap
// POSTs the existing /decision/act route; the 15s auto-refresh re-renders
// canonical queue state afterwards.
async function handleDecisionActClick(ev) {
  const btn = ev.target.closest('.dec-act');
  if (!btn) return;
  const dec = btn.dataset.dec;
  const action = btn.dataset.action;
  if (!dec || !action) return;
  let url = `/decision/act/${dec}?action=${action}`;
  if (btn.dataset.minutes) url += `&minutes=${btn.dataset.minutes}`;
  const originalText = btn.textContent;
  btn.classList.add('busy');
  try {
    const r = await assistantPost(url, {});
    const t = await r.text();
    if (r.ok) {
      btn.classList.remove('busy'); btn.classList.add('ok');
      btn.textContent = '✓ ' + originalText;
      const row = btn.closest('[data-dec-row]');
      if (row) { row.style.opacity = '0.35'; row.style.transition = 'opacity 0.5s'; }
    } else {
      btn.classList.remove('busy'); btn.classList.add('err');
      btn.textContent = '✗ ' + (t || 'failed');
      setTimeout(() => { btn.classList.remove('err'); btn.textContent = originalText; }, 2500);
    }
  } catch (e) {
    btn.classList.remove('busy'); btn.classList.add('err');
    btn.textContent = '✗ ' + (e.message || 'no server');
    setTimeout(() => { btn.classList.remove('err'); btn.textContent = originalText; }, 2500);
  }
}
document.addEventListener('click', handleDecisionActClick);

// Delegated click handler for TODO row tools.
// Cycle: null → true → false → null (matches the dispatcher's three buckets).
async function handleTodoToolsClick(ev) {
  const btn = ev.target.closest('.tool-btn');
  if (!btn) return;
  const id = btn.dataset.id;
  if (!id) return;

  // ─── autoDispatch absolute-set (segmented tri-state) ───
  if (btn.classList.contains('td-set')) {
    if (btn.classList.contains('active')) return; // already at this value, no-op
    const value = btn.dataset.value; // 'true' | 'false' | 'null'
    const originalText = btn.textContent;
    btn.classList.add('busy');
    try {
      const r = await assistantPost(`/toggle/${id}?flag=autoDispatch&value=${value}`, {});
      if (r.ok) {
        // Visually move .active to this button immediately so the user sees
        // the absolute-set semantics. The 15s auto-refresh will re-render
        // canonical state too.
        const group = btn.parentElement.querySelectorAll('.td-set');
        group.forEach(b => b.classList.remove('active'));
        btn.classList.remove('busy'); btn.classList.add('active', 'ok');
        btn.textContent = '✓ ' + originalText;
        setTimeout(() => { btn.classList.remove('ok'); btn.textContent = originalText; }, 1200);
      } else {
        const t = await r.text();
        btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (t || 'failed');
      }
    } catch (e) {
      btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (e.message || 'no server');
    }
    return;
  }

  // ─── Remove TODO (soft-delete via /remove/<id>) ───
  if (btn.classList.contains('td-remove')) {
    if (!confirm(`Remove ${id}?

Soft-delete: TODO is moved into the 'removed[]' array of assistant-todo.json (recoverable, but disappears from the dashboard).`)) return;
    btn.classList.add('busy'); btn.textContent = 'Removing…';
    try {
      const r = await assistantPost(`/remove/${id}`, {});
      const t = await r.text();
      if (r.ok) {
        // Hide the row immediately; auto-refresh will confirm
        const row = btn.closest('.row.todo-row');
        if (row) { row.style.opacity = '0.3'; row.style.transition = 'opacity 0.5s'; }
        btn.classList.remove('busy'); btn.classList.add('ok'); btn.textContent = '✓ removed';
      } else {
        btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (t || 'failed');
      }
    } catch (e) {
      btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (e.message || 'no server');
    }
    return;
  }

  // ─── Dispatch now: force Bucket B at next pulse ───
  if (btn.classList.contains('td-dispatch')) {
    if (!confirm(`Force ${id} to dispatch at next Assistant pulse?

This sets autoDispatch=true and clears dispatchedAt/dispatchedWs.
If the TODO was deferred/blocked/done, it will be reopened.`)) return;
    btn.classList.add('busy'); btn.textContent = 'Queueing…';
    try {
      const r = await assistantPost(`/dispatch-now/${id}`, {});
      const t = await r.text();
      if (r.ok) {
        btn.classList.remove('busy'); btn.classList.add('ok'); btn.textContent = '✓ queued';
      } else {
        btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (t || 'failed');
      }
    } catch (e) {
      btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (e.message || 'no server');
    }
    return;
  }

  // ─── Toggle the inline context textarea ───
  if (btn.classList.contains('td-context-toggle')) {
    const box = document.querySelector(`.todo-context[data-id="${CSS.escape(id)}"]`);
    if (!box) return;
    const wasHidden = box.hasAttribute('hidden');
    if (wasHidden) {
      box.removeAttribute('hidden');
      const ta = box.querySelector('.td-context-text');
      if (ta) ta.focus();
    } else {
      box.setAttribute('hidden', '');
    }
    return;
  }

  // ─── Append context: POST textarea body to /append-detail/<id> ───
  if (btn.classList.contains('td-context-save')) {
    const ta = document.querySelector(`.td-context-text[data-id="${CSS.escape(id)}"]`);
    if (!ta) return;
    const body = (ta.value || '').trim();
    if (!body) { ta.focus(); return; }
    btn.classList.add('busy'); btn.textContent = 'Saving…';
    try {
      const r = await assistantPost(`/append-detail/${id}`, {
        headers: {'Content-Type': 'text/plain; charset=utf-8'},
        body: body,
      });
      const t = await r.text();
      if (r.ok) {
        btn.classList.remove('busy'); btn.classList.add('ok'); btn.textContent = '✓ appended';
        ta.value = '';
        // Auto-collapse + let the 15s refresh redraw the new detail length.
        const box = document.querySelector(`.todo-context[data-id="${CSS.escape(id)}"]`);
        if (box) setTimeout(() => box.setAttribute('hidden', ''), 800);
      } else {
        btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (t || 'failed');
      }
    } catch (e) {
      btn.classList.remove('busy'); btn.classList.add('err'); btn.textContent = '✗ ' + (e.message || 'no server');
    }
    return;
  }
}
document.addEventListener('click', handleTodoToolsClick);
"""

    body = f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>Assistant</title>
<meta name="assistant-api-token" content="{e(page_token())}">
<style>{css}</style>
<script>{js}</script>
</head><body>

<main id="dashboard-content" data-snapshot-at="{snapshot_at or ''}"
      data-rendered-at="{rendered_at}" data-fresh-seconds="{OVERVIEW_FRESH_SECONDS}"
      data-visible-cards="{OVERVIEW_VISIBLE_CARDS}">
<div class="dashboard-header"><h1>Assistant</h1>
  <span class="meta">See what needs your attention and what you can finish.</span></div>
<p class="snapshot-status" id="snapshot-status" role="status">Checking when your sessions last updated...</p>
<p class="snapshot-status" id="refresh-error" role="status"></p>
<div class="dashboard-header">
  <button class="btn" id="refresh-dashboard" onclick="refreshDashboard(true)">Reload page</button>
  <span class="meta" id="refresh-note">Checks for updates every 15 seconds.</span>
</div>
{pulse_alert_html}
<details class="service-details" data-context-key="service-health"><summary>Settings and background services</summary>
{mode_html}
{pulse_health_html}
<p>The page checks for updates every 15 seconds, except while you're reading expanded details.</p>
</details>

<div class="tabs">
{tab_buttons}
</div>

{tab_panels}

<details class="footer"><summary>Technical details</summary>
<p>Session data: <code>~/.claude/cache/world.json</code>.
Saved action history: <code>~/.architect/orchestrator-ledger/</code>.</p>
<p>Writing reference: <a href="https://developers.google.com/style/tone">Google's voice and tone guide</a>.</p>
</details>
</main>
</body></html>
"""
    # The page now holds the token, so only its owner may read it. A temporary file with the
    # right mode, then a rename, means it is never readable by others, even before the rename.
    # mkstemp makes a file of its own name, readable by its owner only, so two renders at once (the page
    # service every 30 seconds and every change a button makes) never share one.
    descriptor, temporary = tempfile.mkstemp(prefix=DASHBOARD_HTML.name + ".", suffix=".tmp", dir=DASHBOARD_HTML.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(body)
        os.replace(temporary, DASHBOARD_HTML)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    # Legacy redirect for the old TODO bookmark
    TODO_HTML.write_text(
        '<!doctype html><meta http-equiv="refresh" content="0; url=assistant-dashboard.html#todos">'
    )
    print(f"wrote {len(body)} bytes (awaiting={awaiting_n}, todos_p0_p1={p0_p1})")


if __name__ == "__main__":
    render()
