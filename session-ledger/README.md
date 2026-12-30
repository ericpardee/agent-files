# session-ledger

Automatic catalog of every Claude Code and Codex CLI session. Each session gets a short
distilled entry (outcome, artifacts, open threads, what happened on each of
its recent days, resume command) appended to a single markdown ledger file,
newest first. A sweep at 02:30 and 19:30 catches sessions the SessionEnd hook
missed, and a weekly "dream" pass cleans the file up. The evening sweep
distills sessions that are still open, so a digest that runs at night sees
the day's work.

Excerpts pair each typed user prompt with its latest public assistant response.
Earlier completed work remains visible when a later turn changes topic. When
the excerpt exceeds its character cap, space is shared across turns with more
room reserved for responses than prompts. Tool output and internal reasoning
are excluded, and summaries treat omitted details as unknown. A `--- DAY
YYYY-MM-DD ---` marker opens each local day in the excerpt, and the entry ends
with one `- On YYYY-MM-DD:` line for each of the session's three most recent
days, so a reader can tell what happened on a given day in a session that
spans several. A Claude Code session started headless (`claude -p`, by a
script or an agent) gets a `- Started: headless` line, so a reader never
takes a dispatched agent's work for the user's own.

Portable across machines: all machine-specific values (including the ledger
destination) live in `~/.claude/session-ledger.env`, which is never
committed. On a Mac with Obsidian, point `LEDGER_FILE` at a vault note; on a
work Mac, point it at any plain markdown file.

## Install on a new machine

```bash
git clone git@github.com:ericpardee/agent-files.git ~/Development/github.com/ericpardee/agent-files
cd ~/Development/github.com/ericpardee/agent-files/session-ledger
./install.sh /path/to/ledger.md
python3 ledger.py --seed --days 14
```

Already cloned? `git pull` then rerun `./install.sh` (it is idempotent).

The installer:

1. Writes `~/.claude/session-ledger.env` if missing (commented template).
2. Installs two launchd agents (sweep at 02:30 and 19:30, weekly dream
   Sunday 03:30) with logs going to `~/.claude/session-ledger.log`.
3. Merges a SessionEnd hook into `~/.claude/settings.json` (skipped if
   already present).

## Secondary installs

Run `install.sh` with `CLAUDE_CONFIG_DIR` exported to a second config dir
(for example a work sandbox) and it installs a separate pair of agents whose
labels carry a suffix taken from that dir's parent, with their own env file,
state, log and lock under that dir. Those plists pin `CLAUDE_CONFIG_DIR` so
the agents run against the right install.

The default install deliberately leaves `CLAUDE_CONFIG_DIR` out of its
plists. Claude Code keys its Keychain credential on whether the variable is
present, so exporting it, even as `~/.claude`, makes `claude -p` under
launchd report "Not logged in" and every distill fails.

`LEDGER_FILE` may live inside an iCloud-synced Obsidian vault
(`~/Library/Mobile Documents/...`). macOS TCC attributes a launchd agent's
file access to the agent's program and refuses iCloud Drive paths to a
`python3` program with `Operation not permitted`, so the plists start
`ledger.py` through `/bin/bash -c 'exec /usr/bin/python3 ...'`, which is
allowed. Keep that wrapper if you edit the templates.

A sweep in which every distill attempt fails exits non-zero, so
`launchctl print gui/$(id -u)/com.claude-session-ledger.nightly` shows a
non-zero last exit code the next morning.

## Codex CLI

Codex sessions are part of the same ledger. The sweep reads Codex rollouts
(`$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl`, `~/.codex` by default)
next to Claude transcripts; entries for them end in `codex resume <id>`.
Only interactive sessions count: `codex exec` runs and spawned subagent
threads are skipped, and Codex's injected context blocks are not prompts.

The installer adds a `SessionEnd` command hook to Codex's `hooks.json`, or to
`config.toml` when that file already holds the hook definitions and there is no
`hooks.json` (Codex warns when one layer uses both), and only once (set
`CODEX_HOME` first for a secondary install). Set `SESSION_LEDGER_SKIP=1` to keep
a throwaway session, such as a test run, out of the ledger. Codex passes the same stdin
JSON as Claude Code (`session_id`, `cwd`, `transcript_path`), so the one
hook script serves both. SessionEnd hooks are capped at three seconds; the
hook only spawns the distill and returns. Codex runs a user-defined hook
only once its hash is recorded as trusted in `hooks.state`; the installer
asks `codex app-server` for the hook's key and hash and records them, and
rerunning `install.sh` re-trusts a hook whose command line changed.

Distillation can run on either CLI. `DISTILL_TOOL=codex` uses
`codex exec --ephemeral -s read-only` with `CODEX_MODEL` (empty means the
model configured in Codex) at `CODEX_REASONING_EFFORT` (default `low`).
Ephemeral matters: a non-ephemeral run would leave a rollout that the next
sweep would treat as a session.

## Config reference

`~/.claude/session-ledger.env`, `KEY=VALUE` lines. Process environment
variables with the same names override the file.

| Key | Default | Meaning |
| --- | --- | --- |
| `LEDGER_FILE` | required | Markdown file entries are appended to |
| `MODEL` | `claude-sonnet-5-5` | Model for distill and dream calls |
| `PROJECTS_DIR` | `~/.claude/projects` | Claude Code transcript location |
| `MIN_NEW_PROMPTS` | `1` | New user prompts needed before redistilling |
| `MAX_EXCERPT_CHARS` | `40000` | Cap on excerpt sent to the model; each turn gets an equal share |
| `PUSHOVER_APP_TOKEN`, `PUSHOVER_USER_KEY` | unset | When both are set, a failed sweep or dream sends a Pushover alert titled `session-ledger failed` naming the install. `run-alerted.sh`, the launchd entry point, also alerts when `ledger.py` could not run or crashed before reporting (python missing, Xcode license, traceback). Per-session hook failures never alert; the nightly sweep retries them |
| `ALERT_ROUTER_URL`, `ALERT_ROUTER_TOKEN` | unset | URL of an alert router that accepts `POST /event` JSON with a bearer token. When set, a failed sweep or dream, a per-run heartbeat, and an `ok` event after each clean scheduled run (which closes that install's open failure) go there and Pushover is not used; events the router cannot take wait in `session-ledger.spool.jsonl` and are resent on the next scheduled run |
| `INSTALL_LABEL` | `default` | Name of this install in the alert router's events (one per machine or config dir) |
| `CODEX_SESSIONS_DIR` | `$CODEX_HOME/sessions` or `~/.codex/sessions` | Codex rollouts to sweep; `none` disables |
| `DISTILL_TOOL` | `claude` | `claude` (claude -p) or `codex` (codex exec) |
| `CLAUDE_SAFE_MODE` | `0` | `1` runs `claude -p` with `--safe-mode`, so a summary does not load the standing instructions, skills and hooks it has no use for |
| `CODEX_MODEL` | unset | Model for `codex exec` distills; unset uses Codex's configured model |
| `CODEX_REASONING_EFFORT` | `low` | Reasoning effort for `codex exec` distills |
| `BACKFILL_MAX_AGE_DAYS` | `30` | A never-seen session older than this is marked stale, not distilled; `--seed --days N` backfills deliberately |
| `POST_SWEEP_CMD` | unset | Shell command run after a sweep that distilled at least one session, and after a successful dream (for example a script that commits and pushes the ledger). 300s timeout, exit code logged |

Other files:

- `~/.claude/session-ledger.state.json` tracks per-session progress
- `~/.claude/session-ledger.log` one line per action or skip
- `~/.claude/session-ledger.lock` prevents hook and cron collisions
- `~/.claude/session-ledger-backups/` the ledger before each weekly clean-up
- `~/.claude/session-ledger-runs/` cwd for `claude -p` calls (recursion
  guard: sessions created there are never cataloged)

## Modes

```bash
python3 ledger.py --sweep              # distill sessions with new activity
python3 ledger.py --session <path|id>  # distill one session (hook uses this)
python3 ledger.py --seed --days 14     # backfill recent sessions
python3 ledger.py --dream              # weekly consolidation
python3 ledger.py --scrub              # reduce token shapes already in the ledger
python3 ledger.py --sweep --dry-run    # any mode: print, write nothing
```

Every write reduces token-shaped strings (cloud access keys, GitHub, Slack,
Atlassian and API tokens, private key blocks, URLs with credentials, 32-hex
values next to a credential word) to their type and last four characters, so a
summary that quotes a credential cannot make a secret lint reject the ledger.
A 32-hex identifier that sits next to a credential word is reduced too, because
such a lint rejects it either way. A private key block goes whole (header, body
and footer), also when it is quoted with `>` or its lines were joined into one.

A URL is read the way RFC 3986 splits it. A user and password before the host
are removed. So is text after the host's colon that is not a port number, up to
the next `@`: that is a password holding a `/`, `?` or `#` (an `ssh` URL is the
exception, since `ssh://git@host:org/repo.git@v1` is a path). A URL without a
password keeps its text, with one exception: in an `http` or `https` URL with a
colon before its first slash (`host:port`), a later `@` is written `%40`,
because such a lint reads `host:port/path@` as a user and a password.

Two shapes cannot be told apart from ordinary text and stay as they are. One is
a password that holds a `/`, `?` or `#` and starts with at most five digits
followed by one of those characters, a closing bracket or a quote mark: the URL
then reads as `host:port`. The other is a line of a key block that has no
footer, when the line is shorter than 20 characters or holds no upper-case
letter or no digit: nothing tells it from a word or a path.

One shape is removed although it holds no password: two Markdown links side by
side with nothing between them but punctuation, the first a `host:port` URL
with no path and the second holding an `@`, read as one URL with a user and a
password and become a single `[credentials removed]` marker.

`--scrub` applies the same pass to a ledger written before this existed, to its
history and to the `.bak` file older versions left next to it, then runs the post-sweep
command whether or not anything changed. It exits non-zero
when that command fails, and when another run holds the lock (nothing is
changed then; run it again). With `--dry-run` it prints how many lines it would
change or remove.

## How the dream pass works

Weekly, `--dream` cleans up the ledger in code and then asks the model for two
short lists. The model never rewrites the file, so a ledger of any size works.

The clean-up:

- Entries are sorted by date, newest first.
- A session keeps its newest entry. Older ones move, word for word, to
  `<ledger name>-history.md` next to the ledger, which is only ever added to.
- An entry that covers several sessions (older versions merged related work)
  stays until each of them has a newer entry of its own.

The model then reads the newest entries, up to 150,000 characters, and answers
with JSON:

- Facts for the `## Promote to memory` section at the top, for human review.
- Open threads that a newer entry shows finished, each with a quote that proves
  it. A thread is marked only when it is a whole item of its line and the quote
  stands word for word in what the newer entry says about a later or the same
  day. It is struck through in place, `~~thread~~ (done, see <date> <id>)`, so
  a wrong call hides nothing, and the entry as it was goes to the history.

Nothing is written unless every session id, Claude Code or Codex, is still in
the ledger and every entry is in the ledger or the history. Otherwise the run
leaves the files alone and exits non-zero. An answer with the wrong shape is
asked for once more. When that fails too, or the model call itself fails, the
clean-up stays, the old promote list stays, and the run exits non-zero. Each write is preceded by a dated copy of the ledger in
`~/.claude/session-ledger-backups/`; the newest eight are kept.

When another run holds the lock, `--dream` waits up to 15 minutes and then
fails, because its next chance is a week away.

## Cost

Sonnet by default. Roughly one short call per active session per day (the
excerpt is capped at `MAX_EXCERPT_CHARS`), plus one larger call per week for the
dream pass. A day with five active sessions costs a few cents.

Distill calls get five minutes each, the dream call fifteen. It usually
answers within a minute.

## Uninstall

```bash
launchctl bootout "gui/$(id -u)/com.claude-session-ledger.nightly"
launchctl bootout "gui/$(id -u)/com.claude-session-ledger.dream"
rm ~/Library/LaunchAgents/com.claude-session-ledger.*.plist
```

Then remove the `session-ledger` entry from `hooks.SessionEnd` in
`~/.claude/settings.json`, and optionally delete
`~/.claude/session-ledger.{env,state.json,log}`,
`~/.claude/session-ledger-runs/` and `~/.claude/session-ledger-backups/`.
