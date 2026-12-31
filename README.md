# agent-files

How two coding agents share one memory.

Claude Code and Codex CLI are used interchangeably here, on more than one machine, and neither is allowed to own the memory. Everything an agent should remember lives in plain markdown files under git, in four layers. Both agents read and write the same files, a nightly job distills every session into a ledger, and an assistant on a home server reads the ledgers to answer "what was I working on." This repository holds the rules, the tooling, and the templates. The memory content itself is private and lives elsewhere.

## The four layers

| Layer | What it holds | Who writes it | Who reads it | In this repo |
| --- | --- | --- | --- | --- |
| 1. Standing rules | How work should be done: shell habits, writing rules, verification rules, and the rituals for the other three layers | You. The "twice rule": the second time you correct the same thing, the agent writes it here in the same turn | Both agents, at the start of every session | `CLAUDE.md`, `AGENTS.md`, `codex/` |
| 2. Per-project memory | One fact per file plus an index, keyed by the repository a session runs in: who you are, corrections with their reasons, ongoing constraints, pointers to external resources | The agent, when it learns something the repo and git history do not record | The same agent next session in that project. Both tools resolve the same directory | `bin/agent-memory-dir` |
| 3. External memory hub | The current state of every live initiative: an always-read `INDEX.md`, one spoke file per workstream, a credential pointer registry, a dated log | The agent at session end, following a ritual in the hub's own `CLAUDE.md` | The agent at session start; the assistant on a timer | `external-memory/` |
| 4. Session ledger | What happened in each session: outcome, artifacts, open threads, and the command to resume it | Automatic: a SessionEnd hook, a nightly sweep, a weekly consolidation | You ("where was that conversation"), the assistant for recaps | `session-ledger/` |

Layers 1, 2 and 4 are per machine. Layer 3 is a git repository of its own, one per identity (personal work and employer work never share a hub), so it travels between machines and the assistant can clone it read-only.

Layer 2 is optional. An install that loads the hub with a SessionStart hook and routes every memory change through an approval queue can turn per-project memory off and keep one curated memory: agents queue changes as they learn them, you approve the batch once at `/memq` or in a dialog when the session exits, a PreToolUse hook refuses direct writes to the hub's memory files, and the hooks live in the hub's own `claude/hooks/` directory.

## How a fact travels

```mermaid
flowchart LR
    S[Coding session] -->|durable fact| M[2. Per-project memory]
    S -->|state of an initiative| H[3. External memory hub]
    S -->|session ends: hook| L[4. Session ledger]
    R[1. Standing rules] --> S
    M --> S
    H --> S
    L --> A[Assistant on the home server]
    H --> A
    M --> A
    N[Nightly sweep and weekly dream] --> L
```

1. A session learns something durable. The agent saves it as a per-project memory, or, if it is the state of an initiative, appends a dated line to the hub spoke.
2. The session ends. A hook hands the transcript to `session-ledger`, which writes a four-line entry to the ledger within seconds. A nightly sweep catches sessions the hook missed. A weekly pass keeps the newest entry of each session and lists facts worth promoting to memory.
3. File sync carries the memory directories and ledgers to the home server; the hubs arrive through GitHub on a timer.
4. The assistant reads layers 2 through 4. It never sees a transcript; the ledger entry is all it knows about a session.

Only one step needs discipline: the append at the end of a session that changed an initiative's state. Everything else is automatic or happens on the way in.

## Design choices, and why

- **Markdown in git, never a database.** The agent reads the whole hub every session, so the format must be readable in one pass and diffable when the agent edits it. If search outgrows `rg`, derive a disposable index; the files stay the source of truth.
- **Line caps enforced by a git hook.** Unbounded memory becomes unread memory. A hub's `INDEX.md` is capped at 150 lines and each spoke at 100; when a cap hits, the agent prunes resolved state before adding anything. The caps are what keep the memory curated instead of accreted.
- **Pointers, never secrets.** The hub's `ACCESS.md` records which env var, profile, or vault item holds a credential. The linter rejects token shapes before a commit and again in the commit message.
- **A vocabulary blocklist per hub.** Some content belongs somewhere else on purpose (candid notes about people, anything a synced clone must never carry). The hub names the words that mark it and the hook refuses the commit.
- **One memory, two tools.** Codex's native memory feature stays off and Claude's per-project directory is canonical, so switching tools loses nothing and there is one thing to maintain.
- **The ledger never loses a resume line.** The weekly consolidation is model-written; if the model drops an entry, the original is restored verbatim and the pass still lands.
- **Failures page you.** Every scheduled piece sends a Pushover alert when it fails, with the source in the title. A memory system that silently stops writing is worse than none.

## What is in this repository

- `session-ledger/`: the SessionEnd hook, the nightly sweep, the weekly dream pass, the installer, and the tests. Portable: machine-specific values live in an untracked env file; launchd-managed on macOS.
- `external-memory/`: the hub pattern with `scaffold.sh`, a lint that runs as a git hook (line caps, secret shapes, blocked vocabulary), and templates for `CLAUDE.md`, `INDEX.md`, `ACCESS.md`, `LOG.md`, and an initiative spoke.
- `codex/AGENTS-memory-section.md`: the section of Codex's `AGENTS.md` that describes the whole chain and Codex's step in it.
- `bin/agent-memory-dir`: prints the per-project memory directory both agents share. `bin/claude-title` copies a session's generated title for `/rename`. `bin/slack-drafts` lists and deletes your own Slack drafts, so a revised draft replaces the old one instead of piling up next to it (see `slack-drafts/README.md`).
- `skills/`: `codex-gate` (cross-model review gate with a fix-or-rebut loop), `gemini-gate` (the same gate with Gemini through OpenCode's read-only agent), `codex` (Codex CLI reference), `advanced-prompt-improver`, `deliverable-check`, `codex-web-render`, `freeing-disk-space`.
- `statusline.py`: status bar with an account badge that flags a wrong-account session, and the session ID on its last line.
- `settings.json`: a starting point for `~/.claude/settings.json` that wires the hook and the status line, prompts before a message is sent, and keeps `~/.ssh/id_*` and the AWS credentials file unread (add your other keys by name). Copy it; the live file holds private settings and stays out of this repository.
- `CLAUDE.md`, `AGENTS.md`: the standing rules as installed.

## Adopt it

```bash
git clone git@github.com:ericpardee/agent-files.git ~/Development/github.com/ericpardee/agent-files
cd ~/Development/github.com/ericpardee/agent-files

# layer 4: the ledger (hook, nightly sweep, weekly dream)
session-ledger/install.sh ~/path/to/ledger.md
python3 session-ledger/ledger.py --seed --days 14

# layer 3: a private hub for your own initiatives
external-memory/scaffold.sh ~/path/to/my-memory "My"

# skills and helpers
ln -s "$PWD"/skills/* ~/.claude/skills/
ln -s "$PWD"/bin/* ~/.local/bin/
```

Then point your global `CLAUDE.md` and `AGENTS.md` at the hub with the snippet in `external-memory/README.md`, and let the per-project memory (layer 2) fill itself. Each directory's README covers configuration, secondary installs (a second config dir for a work identity), and uninstall. MIT licensed.

## What stays private on purpose

The hubs, the ledgers, the per-project memory directories, and any candid notes about people never appear in this repository. A pre-commit guard (`hooks/`, enabled with `git config core.hooksPath hooks`) refuses any commit carrying a token shape, an absolute home path, or a word from `hooks/blocked-words.txt` or the untracked `hooks/blocked-words.local.txt`. It also refuses to run without that local list, and refuses a commit whose author is not the address in `git config guard.authorEmail`. It is a net and no substitute for reading the diff. What you see here is the shape of the system; the content is the point of keeping it.

## Links

- [Claude Code Local Docs](https://github.com/ericbuess/claude-code-docs), a local mirror of the official docs
