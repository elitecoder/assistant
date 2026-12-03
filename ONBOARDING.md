# Onboarding Assistant

This is the single "start here" for getting Assistant running on a macOS machine
you have repo access to. `install.sh --apply` renders + installs the LaunchAgent
plists and **(re)loads the always-on set** (the pulse orchestrator + its
dashboard/todo/watcher daemons). The **opt-in** features below (cmux-watcher,
Slack comms, slack-reactor) are copied but **not** loaded — you enable the ones
you want by hand. Each is independent; stop after step 1 if the core is all you
need.

Run `./bin/assistant-doctor.py` at any point for a preflight health check.

---

## 0. Prerequisites

| Requirement | Why | Check / install |
|---|---|---|
| macOS (Apple-Silicon or Intel) | LaunchAgents | — |
| `git`, `python3` ≥ 3.11 | daemons + installer | `python3 --version` |
| A coding agent: [`claude` CLI](https://claude.ai/code) (default), [GitHub Copilot CLI](https://github.com/features/copilot/cli), or Factory `droid` | task sessions, Slack replies, background model jobs | `command -v claude copilot droid` |
| `cmux.app` | Assistant drives Claude in cmux workspaces | install cmux.app, or set `CMUX_BIN` |
| repo access | clone the private repo | your GitHub SSH key |
| `uv` (optional) | faster venvs | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |

The doctor classifies checks **core** (block a working install) vs **optional**
(only needed for a specific feature). A pulse-only install needs only the core row.

## 1. Install

```bash
ASSISTANT_REPO_URL=git@github.com:elitecoder/assistant.git \
  bash <(curl -fsSL https://raw.githubusercontent.com/elitecoder/assistant/main/install-bootstrap.sh)
```

`ASSISTANT_REPO_URL` is overridable because the repo is private — clone over the
SSH identity you actually have. (Don't use the author's `git@github-personal:`
alias; it resolves only on the author's machine.) The bootstrap clones to
`~/dev/assistant`, runs the preflight, and runs `install.sh --apply`. `install.sh`
is idempotent and dry-run by default; re-run it freely.

### Choose your daemons (opt-in)

A bare `install.sh --apply` installs **CORE** — the fleet loop and its
dashboard (pulse, world-scanner, session-context-watcher, assistant-page,
todo-server) — plus workspace numbers. Other feature daemons are **off by
default**.

**You'll be asked.** When you run `./install.sh --apply` from a normal terminal
(including the `bash <(curl …)` bootstrap, which runs on your TTY), it offers
each undecided feature with a one-line explanation and a `[y/N]` prompt:

```
[2.5] Optional features (safe to skip; enable later with --with-<name>)
Memory sync keeps your lessons + semantic memory identical across all your
machines (needs a private git repo; only useful on 2+ machines). Enable? [y/N]
Crash-resume auto-restarts a cmux workspace whose Claude session died … Enable? [y/N]
```

Workspace numbers turn on without a prompt, except during an automatic update,
which never starts a feature you haven't chosen.

Your answer is remembered in `~/.assistant/feature-opt-in`, so **re-runs never
re-ask**. A walk-away (60s timeout) leaves it undecided and re-asks next time.
Headless runs never prompt — the pulse self-update, `curl … | bash` (piped, no
TTY), and CI all default memory sync and crash-resume **off**.

You can also decide up front with flags (which skip the prompt):

| Flag | Turns on | Use it if… |
|---|---|---|
| `--with-memory` | `memory-sync-pull` | you run Assistant on **more than one machine** and want lessons/memory to sync between them |
| `--with-crash-resume` | `workspace-watcher` | you want crashed cmux workspaces auto-resumed |
| `--no-ws-numberer` | turns off `cmux-ws-numberer`, which is on by default | you don't want a `[N]` suffix and a distinct sidebar color on every cmux workspace |
| `--with-all` | all of the above | — |

```bash
./install.sh --apply --with-memory          # core + cross-machine memory, no prompt
./install.sh --apply --with-all             # core + every opt-in feature, no prompt
```

**Changing your mind:** declined a feature and want it now? Re-run with its
`--with` flag (the flag beats a remembered "no"). To be re-asked from scratch,
delete its line from `~/.assistant/feature-opt-in`. Flags/answers only affect
what gets *loaded* — an already-running feature daemon is never torn out (it's
adopted and remembered as enabled), and every feature plist is always copied so
you can enable it later. Slack comms + slack-reactor are separate opt-ins with
their own token setup (below) — never auto-loaded even with `--with-all`.

---

## Activation runbook (ordered — the installer prints this too)

### CORE — the always-on set (loaded by `install.sh --apply`)

`install.sh --apply` already **(re)loaded** the always-on set: the pulse
orchestrator (every ~5 min it dispatches autoDispatch TODOs and clears stale
cards) plus its independent companion agents — the
dashboard page renderer, the todo server, the session-context watcher, the
workspace watcher, and the world scanner. These are separate LaunchAgents;
loading one does **not** load the others (the installer loads each). Verify:

```bash
launchctl list | grep com.assistant
stat -f '%Sm' ~/.claude/cache/world.json   # should refresh within ~30s
```

The Observer is off by default. It's the model that checks each workspace so
the pulse can merge, clean up, or nudge it. To turn it on, set
`{"observer": {"enabled": true}}` in `~/.assistant/config.json` and run the
pulse with `ASSISTANT_WATCHER=1`. See the
[Observer settings](docs/configuration.md#observer).

If any is missing (e.g. you skipped `--apply`), load it directly and idempotently:

```bash
# `bootout` first makes re-loading safe if it's already registered
launchctl bootout gui/$UID/com.assistant.assistant-pulse 2>/dev/null || true
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.assistant.assistant-pulse.plist
```

### OPTIONAL — workspace-signal pings

Only needed if you want the "a workspace needs your input / finished" pings
(including through Slack comms). Loads the cmux event watcher:

```bash
launchctl load ~/Library/LaunchAgents/com.mukul.assistant-cmux-watcher.plist
```

### OPTIONAL — Slack comms (bidirectional)

A private Slack channel becomes a 1:1 line to this machine: it pings you about
actions + workspace signals + heartbeat staleness, and a warm Claude session
answers your messages. Requires the cmux-watcher above for workspace pings.

1. Create a **private** Slack channel (e.g. `#assistant-comms`) and `/invite` the bot.
2. Add bot scopes at api.slack.com/apps → OAuth → Bot Token Scopes:
   `chat:write` + `groups:history` (private channel) or `channels:history`
   (public); for a DM target instead, `chat:write` + `im:write` + `im:history`.
   Reinstall the app if scopes changed. (The setup preflight tells you exactly
   which scope is missing — this list and `bin/assistant-doctor.py` agree.)
3. `export SLACK_BOT_TOKEN=xoxb-…` in `~/.zprofile` (optionally
   `export SLACK_PING_TARGET=C…` = your channel id).
4. Run setup — it validates the token, writes `~/.assistant/config.json` (chmod
   600, token never stored), sends a test message, and runs a **preflight** that
   refuses to print the launch line if a scope/binary/auth check fails:

   ```bash
   ./bin/assistant-comms-setup.sh
   ```

5. When the preflight is green, load the daemon (it prints the exact line):

   ```bash
   launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.assistant.assistant-comms.plist
   # stop with: launchctl bootout gui/$UID/com.assistant.assistant-comms
   ```

The bot is confined to that one channel by a send-gate (`config.slack.allowed_targets`)
enforced with no API call — it can post nowhere else. See
[docs/assistant-comms-onboarding.md](docs/assistant-comms-onboarding.md) for the full design.

### OPTIONAL — Slack emoji → todo capture

React with your machine's emoji on any Slack thread to capture it as a `/todo`.
Needs `SLACK_APP_TOKEN` + `SLACK_BOT_TOKEN` in `~/.zprofile`, and `SLACK_USER_ID` set to
your own Slack user id (in Slack: your profile, the three dots, Copy member ID). The Slack
channel setup also saves one, if its target is your own user id. Without it, what you react
to is saved as an **Ask me** task and never starts by itself (in Pro mode, when it is not set
at all, a reaction from anyone in the channel starts a task, as it did before; set it to
restrict that to you). Then:

```bash
launchctl load ~/Library/LaunchAgents/com.assistant.slack-reactor.plist
```

**If the reactor ran any earlier version, rotate your Slack bot token now: its
log file holds the old one.** The fix stops new leaks; it doesn't clean old
lines.

1. In the Slack app's settings, under OAuth & Permissions, reinstall the app
   to get a new bot token.
2. If the old log also shows an `xapp-` token, regenerate the app-level token
   under Basic Information, App-Level Tokens.
3. Update `SLACK_BOT_TOKEN` (and `SLACK_APP_TOKEN`) in `~/.zprofile`.
4. Restart the reactor with this command:
   `launchctl kickstart -k gui/$(id -u)/com.assistant.slack-reactor`
5. Confirm the old token no longer works. Call `auth.test` with it, for
   example with this command, and expect `invalid_auth` or `token_revoked`:
   `curl -s -X POST -H "Authorization: Bearer <old token>" https://slack.com/api/auth.test`
6. Delete or empty `~/.assistant/logs/slack-reactor.launchd.err`, and any copy
   of it in a backup.

After that, the reactor and the Python services replace token-shaped text in what
they log, and in their crash output, with `<redacted>`. That is pattern matching,
not a guarantee: scripts that only `print` are not covered, nor is a token split
across two writes. See [slack-reactor/README.md](slack-reactor/README.md).

### PRO MODE — the Work queue

`./install.sh --apply --pro` loads the Work queue server
(`com.assistant.work-queue`) at `http://127.0.0.1:8851/`, and `--no-pro`
unloads it. The dashboard's Pro mode switch loads and unloads it the same way,
and the server exits on its own within seconds once Pro mode is off. From a terminal, the installer asks whether to link each source you
haven't linked yet. Link or check them yourself anytime:

```bash
./bin/work-queue-setup.py status
./bin/work-queue-setup.py link gmail --account you@gmail.com   # asks for an app password
./bin/work-queue-setup.py link slack      # or calendar --account you@gmail.com, outlook, github
./bin/work-queue-setup.py check
```

Gmail needs a Google app password and Calendar its secret iCal address;
[docs/work-queue.md](docs/work-queue.md#gmail-app-password) has the steps.

### OPTIONAL — cross-machine memory

The installer's memory step (interactive) offers: (1) owner sync from a private
memory repo, or (2) local-only semantic memory at `~/.assistant/mem0/`. Pick (2)
unless you are the owner with that repo's SSH access.

---

## Troubleshooting

- **Nothing happens after loading pulse** → `./bin/assistant-doctor.py` (core
  checks); tail `~/.assistant/logs/assistant-pulse.launchd.err`.
- **A log file is huge** → every five minutes the Assistant trims logs past
  20 MB to their last 5 MB and deletes the older lines; there is no backup.
  The first time, it shows a card and waits 24 hours. To change the limits or
  turn trimming off, add a `logs` entry alongside your existing keys in
  `~/.assistant/config.json`, such as `{"mode": "pro", "logs": {"cap_mb": 0}}`,
  and check the file with `python3 -m json.tool ~/.assistant/config.json`; see
  [Configuration](docs/configuration.md).
- **Comms pings but never replies** → almost always a missing Slack scope or the
  warm-session `claude` binary. `./bin/assistant-doctor.py --only slack` names it.
- **A daemon won't launch** → check the plist rendered correctly:
  `grep -o '__[A-Z]*__' ~/Library/LaunchAgents/com.assistant.*.plist` should
  return nothing (any surviving `__TOKEN__` means the installer didn't substitute).
- **The Work queue page doesn't load** → read
  `~/.assistant/logs/work-queue.launchd.err`. The server stays stopped when
  Pro mode is off or when another process holds its port. After you free the
  port, run `launchctl kickstart -k gui/$UID/com.assistant.work-queue`.
- **Re-run the installer** anytime — it's idempotent and backs up anything it replaces.
