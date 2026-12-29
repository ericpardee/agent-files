#!/usr/bin/env python3
"""session-ledger: automatic catalog of Claude Code sessions.

Modes:
  --sweep                 distill sessions with new activity since last run
  --session <path|id>     distill one session now (used by the SessionEnd hook)
  --seed [--days N]       catalog all sessions active in the last N days (default 14)
  --dream                 weekly consolidation pass over the ledger file
  --scrub                 reduce token-shaped strings already in the ledger file
  --dry-run               with any mode: print what would happen, write nothing

Config comes from <config dir>/session-ledger.env (KEY=VALUE), where the
config dir is CLAUDE_CONFIG_DIR when set (e.g. a secondary work install)
and ~/.claude otherwise, so each install keeps its own env file, state,
lock, log, and ledger. Process environment variables with the same names
take precedence, which is handy for testing. Only LEDGER_FILE is required.

stdlib only. No third-party imports.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.realpath(
    os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude"))
)
ENV_FILE = os.path.join(CLAUDE_DIR, "session-ledger.env")
STATE_FILE = os.path.join(CLAUDE_DIR, "session-ledger.state.json")
LOCK_DIR = os.path.join(CLAUDE_DIR, "session-ledger.lock")
LOG_FILE = os.path.join(CLAUDE_DIR, "session-ledger.log")
RUNS_DIR = os.path.join(CLAUDE_DIR, "session-ledger-runs")
# Touched when a Pushover alert goes out, so run-alerted.sh (the launchd
# entry point) knows not to send a second one for the same failure.
ALERTED_MARKER = os.path.join(CLAUDE_DIR, "session-ledger.alerted")
# Events the alert router could not take (router down) wait here and are
# resent at the start of the next scheduled run.
SPOOL_FILE = os.path.join(CLAUDE_DIR, "session-ledger.spool.jsonl")

LEDGER_HEADER = "# Coding agent session ledger"
# Ledgers written before Codex support carry the old header; both are valid.
LEGACY_LEDGER_HEADERS = ("# Claude Code session ledger",)
# A ledger entry ends with one "On <date>" line per recent local day of its
# session, newest first, so a daily digest can tell what happened on its day
# in a session that spans several. Older days stay in Outcome.
MAX_DAY_LINES = 3
DAY_LINE_RE = re.compile(r"^[-*]?\s*on (\d{4}-\d{2}-\d{2}):\s*(.*)$", re.IGNORECASE)
RESUME_ID_RE = re.compile(r"--resume ([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
LOCK_STALE_SECONDS = 2 * 60 * 60
# One distill call sends a capped excerpt and returns three lines; the dream
# call sends the whole ledger and rewrites it, which takes well over five
# minutes once the file holds a few dozen entries.
DISTILL_TIMEOUT_SECONDS = 300
DREAM_TIMEOUT_SECONDS = 1800

DEFAULTS = {
    "MODEL": "claude-sonnet-5-5",
    "PROJECTS_DIR": os.path.join(CLAUDE_DIR, "projects"),
    "MIN_NEW_PROMPTS": "1",
    # Each turn gets an equal share, so a long session needs room: at 10000 a
    # session of a dozen turns kept too little of each to say what it did.
    "MAX_EXCERPT_CHARS": "40000",
    # Codex CLI sessions (rollout-*.jsonl). Default: $CODEX_HOME/sessions when
    # CODEX_HOME is set, else ~/.codex/sessions. Set to "none" to ignore Codex.
    "CODEX_SESSIONS_DIR": "",
    # Which CLI distills: "claude" (claude -p, MODEL) or "codex" (codex exec,
    # CODEX_MODEL and CODEX_REASONING_EFFORT; empty model = Codex's default).
    "DISTILL_TOOL": "claude",
    "CLAUDE_SAFE_MODE": "0",
    "CODEX_MODEL": "",
    "CODEX_REASONING_EFFORT": "low",
    # A session never seen before whose last activity is older than this is
    # recorded as stale and not distilled, so a first install (or newly
    # enabled Codex support) does not pour months of history into the top
    # of the ledger. --seed --days N still backfills deliberately.
    "BACKFILL_MAX_AGE_DAYS": "30",
    # Optional shell command run after a sweep that distilled at least one
    # session, and after a successful dream (for example a script that commits
    # and pushes the ledger). Runs via the shell, 300s timeout, exit logged.
    "POST_SWEEP_CMD": "",
    # Optional Pushover alert on any failure exit (a sweep whose distills all
    # failed, a dream pass that could not be applied). Both keys required.
    "PUSHOVER_APP_TOKEN": "",
    "PUSHOVER_USER_KEY": "",
    # Optional alert router: when ALERT_ROUTER_URL is set, failures and a
    # per-run heartbeat go to POST <url>/event with a bearer token, and
    # Pushover is not used. INSTALL_LABEL names this install in the router.
    "ALERT_ROUTER_URL": "",
    "ALERT_ROUTER_TOKEN": "",
    "INSTALL_LABEL": "default",
}

NOISE_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<local-command-",
    "<system-reminder>",
    "<task-notification",
    "<bash-",
    "[Request interrupted",
)

DISTILL_INSTRUCTIONS = """\
You are a session cataloger. Below is a distilled excerpt of one coding-agent
session: the user's typed prompts, the latest public assistant response for
each user turn, and metadata. Responses can include progress on unfinished turns.
A "--- DAY YYYY-MM-DD ---" marker starts each local calendar day of the session.

Return ONLY markdown list lines in this format and NOTHING else. No
heading, no preamble, no code fences, no Resume line, no trailing commentary:

- Outcome: <max 3 lines: what actually happened, was decided, or was shipped>
- Artifacts: <files/PRs/reports touched, or "none">
- Open threads: <unresolved items, or "none">
{day_format}
Base everything only on the excerpt. Be terse and factual.
Preserve completed outcomes from earlier turns when a later turn changes topic.
An omitted or trimmed detail is unknown; it is not evidence that work is unfinished.
{day_rule}
--- SESSION EXCERPT ---
{excerpt}
"""

DREAM_INSTRUCTIONS = """\
You are consolidating a Claude Code session ledger file. Below is the full
current content. Rewrite it and return ONLY the new file content (raw
markdown, no code fences, no commentary). Rules:

1. Keep the first line exactly: {header}
2. Directly under the header, add (or refresh) a short section titled
   "## Promote to memory" listing durable facts worth adding to long-term
   memory, for human review. Keep it under 10 bullets. If nothing qualifies,
   write "- none".
3. Merge duplicate or related entries for the same session or the same thread
   of work into a single entry. When merging, keep the newest date and the
   union of Artifacts and Open threads.
4. Mark clearly resolved threads as closed (change the Open threads line to
   "none (closed)" when a later entry shows the thread was finished).
5. CRITICAL: keep every distinct Resume line (`claude --resume <id>`). When
   entries merge, keep all their Resume lines inside the merged entry.
6. Keep newest entries at the top. Do not invent information.
7. Keep every "- On YYYY-MM-DD:" line, just above the entry's Resume lines.
   When entries merge, keep one line per date (the newest entry's wording),
   at most {max_days}, newest first.
8. Keep every "- Started: headless ..." line with its entry; it says a script
   or an agent ran the session and nobody typed in it.

--- CURRENT LEDGER ---
{ledger}
"""


def log(msg):
    line = "%s %s\n" % (datetime.datetime.now().isoformat(timespec="seconds"), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def read_env_file():
    """KEY=VALUE pairs from the per-install env file, over DEFAULTS."""
    cfg = dict(DEFAULTS)
    if os.path.isfile(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key:
                    cfg[key] = val
    return cfg


_ALERTED = False
# Only the scheduled modes alert; a single --session distill that fails is
# retried by the nightly sweep and would just be noise.
_ALERTS_ENABLED = False


def router_post(cfg, event):
    """POST one event to the alert router named in cfg; spool it on any failure. Never raises."""
    url = (cfg.get("ALERT_ROUTER_URL") or "").rstrip("/")
    if not url:
        return False
    body = json.dumps(event).encode()
    req = urllib.request.Request(url + "/event", data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer %s" % cfg.get("ALERT_ROUTER_TOKEN", "")})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True
    except Exception as exc:
        log("router post failed: %s" % exc)
    try:
        with open(SPOOL_FILE, "a") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError:
        pass
    return False


def replay_spool(cfg):
    """Resend spooled events; drop the ones that deliver. Returns the number delivered."""
    try:
        lines = open(SPOOL_FILE).read().splitlines()
    except OSError:
        return 0
    url = (cfg.get("ALERT_ROUTER_URL") or "").rstrip("/")
    keep, sent = [], 0
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        req = urllib.request.Request(url + "/event", data=json.dumps(ev).encode(), headers={
            "Content-Type": "application/json", "Authorization": "Bearer %s" % cfg.get("ALERT_ROUTER_TOKEN", "")})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    sent += 1
                    continue
        except Exception:
            pass
        keep.append(line)
    if keep:
        with open(SPOOL_FILE, "w") as fh:
            fh.write("\n".join(keep) + "\n")
    else:
        try:
            os.remove(SPOOL_FILE)
        except OSError:
            pass
    return sent


def send_heartbeat(cfg):
    """One heartbeat per scheduled run so the router can notice a silent install."""
    if cfg.get("ALERT_ROUTER_URL"):
        router_post(cfg, {"source": "session-ledger", "check": cfg.get("INSTALL_LABEL") or "default",
                          "kind": "heartbeat", "state": "ok", "detail": "scheduled run finished"})


def send_recovery(cfg):
    """Close this install's open failure, if any, after a scheduled run that ended cleanly.

    The router files failures and heartbeats under separate fingerprints, so a
    heartbeat proves the install is alive but never clears a failure.
    """
    if cfg.get("ALERT_ROUTER_URL"):
        router_post(cfg, {"source": "session-ledger", "check": cfg.get("INSTALL_LABEL") or "default",
                          "state": "ok", "detail": "scheduled run finished cleanly"})


def notify_failure(msg):
    """Pushover alert for a failure exit, when both Pushover keys are configured.

    Reads the env file directly so it works from die() before or after config
    load. Sends at most once per process. Never raises.
    """
    global _ALERTED
    if _ALERTED or not _ALERTS_ENABLED:
        return
    _ALERTED = True
    try:
        cfg = read_env_file()
        if cfg.get("ALERT_ROUTER_URL"):
            router_post(cfg, {"source": "session-ledger", "check": cfg.get("INSTALL_LABEL") or "default",
                              "state": "fail", "detail": ("%s: %s" % (CLAUDE_DIR, msg))[:1000],
                              "human_required": False, "fix_hint": "read session-ledger.log on that machine"})
            with open(ALERTED_MARKER, "w") as fh:
                fh.write(datetime.datetime.now().isoformat(timespec="seconds") + "\n")
            return
        token = os.environ.get("PUSHOVER_APP_TOKEN") or cfg.get("PUSHOVER_APP_TOKEN")
        user = os.environ.get("PUSHOVER_USER_KEY") or cfg.get("PUSHOVER_USER_KEY")
        if not token or not user:
            return
        data = urllib.parse.urlencode({
            "token": token,
            "user": user,
            "title": "session-ledger failed",
            "message": ("%s: %s" % (CLAUDE_DIR, msg))[:1000],
            "priority": 1,
        }).encode()
        req = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data)
        with urllib.request.urlopen(req, timeout=10) as resp:
            log("pushover alert sent (HTTP %d)" % resp.status)
        with open(ALERTED_MARKER, "w") as fh:
            fh.write(datetime.datetime.now().isoformat(timespec="seconds") + "\n")
    except Exception as exc:  # alerting must never mask the original failure
        log("pushover alert failed: %s" % exc)


def die(msg, code=1):
    sys.stderr.write("session-ledger: %s\n" % msg)
    if code:
        notify_failure(msg)
    sys.exit(code)


def load_config():
    cfg = read_env_file()
    for key in ("LEDGER_FILE", "MODEL", "PROJECTS_DIR", "MIN_NEW_PROMPTS", "MAX_EXCERPT_CHARS",
                "POST_SWEEP_CMD", "CODEX_SESSIONS_DIR", "DISTILL_TOOL", "CLAUDE_SAFE_MODE", "CODEX_MODEL",
                "CODEX_REASONING_EFFORT", "BACKFILL_MAX_AGE_DAYS",
                "PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY",
                "ALERT_ROUTER_URL", "ALERT_ROUTER_TOKEN", "INSTALL_LABEL"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    if not cfg.get("LEDGER_FILE"):
        die(
            "LEDGER_FILE is not set. Add LEDGER_FILE=/path/to/ledger.md to %s "
            "(run install.sh to create it) or export LEDGER_FILE." % ENV_FILE
        )
    cfg["LEDGER_FILE"] = os.path.expanduser(cfg["LEDGER_FILE"])
    cfg["PROJECTS_DIR"] = os.path.expanduser(cfg["PROJECTS_DIR"])
    cfg["MIN_NEW_PROMPTS"] = int(cfg["MIN_NEW_PROMPTS"])
    cfg["MAX_EXCERPT_CHARS"] = int(cfg["MAX_EXCERPT_CHARS"])
    cfg["BACKFILL_MAX_AGE_DAYS"] = int(cfg["BACKFILL_MAX_AGE_DAYS"])
    codex_dir = (cfg.get("CODEX_SESSIONS_DIR") or "").strip()
    if not codex_dir:
        codex_home = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
        codex_dir = os.path.join(codex_home, "sessions")
    cfg["CODEX_SESSIONS_DIR"] = "" if codex_dir.lower() == "none" else os.path.expanduser(codex_dir)
    cfg["DISTILL_TOOL"] = (cfg.get("DISTILL_TOOL") or "claude").strip().lower()
    if cfg["DISTILL_TOOL"] not in ("claude", "codex"):
        die("DISTILL_TOOL must be claude or codex, not %r" % cfg["DISTILL_TOOL"])
    return cfg


# --- locking (atomic mkdir) -------------------------------------------------

def _lock_holder_dead():
    """True if the lock's recorded pid no longer exists."""
    try:
        with open(os.path.join(LOCK_DIR, "pid"), encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def acquire_lock():
    try:
        st = os.stat(LOCK_DIR)
        import time
        if time.time() - st.st_mtime > LOCK_STALE_SECONDS or _lock_holder_dead():
            log("breaking stale lock (%s)" % LOCK_DIR)
            shutil.rmtree(LOCK_DIR, ignore_errors=True)
    except FileNotFoundError:
        pass
    try:
        os.mkdir(LOCK_DIR)
    except FileExistsError:
        log("another instance holds the lock (%s); exiting" % LOCK_DIR)
        return False
    try:
        with open(os.path.join(LOCK_DIR, "pid"), "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        pass
    return True


def release_lock():
    shutil.rmtree(LOCK_DIR, ignore_errors=True)


# --- state -------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(state):
    fd, tmp = tempfile.mkstemp(dir=CLAUDE_DIR, prefix=".session-ledger.state.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1, sort_keys=True)
        os.replace(tmp, STATE_FILE)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- session discovery -------------------------------------------------------

def encode_project_dir(path):
    """Mirror Claude Code's cwd -> project dir encoding.

    Verified against real dirs: every non-alphanumeric character becomes '-'
    (e.g. /Users/x/Development/github.com/y -> -Users-x-Development-github-com-y).  # lint-allow: placeholder path
    """
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(path))


CODEX_ROLLOUT_RE = re.compile(r"^rollout-.*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")


def find_sessions(cfg):
    """Yield (session_id, jsonl_path) for top-level session transcripts.

    Claude Code transcripts live under PROJECTS_DIR/<project>/<id>.jsonl; Codex
    rollouts under CODEX_SESSIONS_DIR/YYYY/MM/DD/rollout-<stamp>-<id>.jsonl.
    Both are keyed by their session id.
    """
    projects_dir = cfg["PROJECTS_DIR"]
    skip_project = encode_project_dir(RUNS_DIR)
    if os.path.isdir(projects_dir):
        for proj in sorted(os.listdir(projects_dir)):
            proj_path = os.path.join(projects_dir, proj)
            if not os.path.isdir(proj_path) or proj == skip_project:
                continue
            for name in sorted(os.listdir(proj_path)):
                if not name.endswith(".jsonl"):
                    continue
                path = os.path.join(proj_path, name)
                if "/subagents/" in path:
                    continue
                yield name[:-6], path
    codex_dir = cfg.get("CODEX_SESSIONS_DIR") or ""
    if codex_dir and os.path.isdir(codex_dir):
        for dirpath, dirnames, filenames in os.walk(codex_dir):
            dirnames.sort()
            for name in sorted(filenames):
                match = CODEX_ROLLOUT_RE.match(name)
                if match:
                    yield match.group(1), os.path.join(dirpath, name)


def resolve_session_arg(cfg, arg):
    """Resolve --session argument (transcript path or session id) to a path."""
    if os.path.sep in arg or arg.endswith(".jsonl"):
        path = os.path.expanduser(arg)
        if os.path.isfile(path):
            return path
        die("transcript not found: %s" % arg)
    for sid, path in find_sessions(cfg):
        if sid == arg:
            return path
    die("no session jsonl found for id %s under %s or %s"
        % (arg, cfg["PROJECTS_DIR"], cfg.get("CODEX_SESSIONS_DIR") or "(no Codex dir)"))


def session_is_excluded(path):
    """Skip subagent transcripts and the recursion-guard runs project."""
    norm = os.path.abspath(path)
    if "/subagents/" in norm:
        return True
    return os.path.basename(os.path.dirname(norm)) == encode_project_dir(RUNS_DIR)


# --- transcript parsing -------------------------------------------------------

def extract_text_from_content(content):
    """Return typed-prompt text from a user record's message.content, or None.

    content is either a plain string or a list of blocks; tool_result-only
    lists carry no typed prompt.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                if text:
                    parts.append(text)
        if parts:
            return "\n".join(parts)
    return None


def is_noise_prompt(text):
    stripped = text.lstrip()
    return stripped.startswith(NOISE_PREFIXES)


def parse_session(path):
    """Parse a session jsonl into the bits the distiller needs.

    Detects the format from the first record: a Codex rollout opens with a
    ``session_meta`` record; anything else is a Claude Code transcript.
    """
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                first = json.loads(raw)
            except ValueError:
                first = None
            break
        else:
            first = None
    if isinstance(first, dict) and first.get("type") == "session_meta":
        return parse_codex_session(path)
    return parse_claude_session(path)


CODEX_IMAGE_TAG_RE = re.compile(r"^\s*<image\b[^>]*>\s*(?:</image>\s*)?", re.IGNORECASE)
# Typed prompts that carry no work: quitting the TUI, slash commands, and the
# AGENTS.md block that older Codex versions injected as a user message.
CODEX_NOISE_EXACT = ("exit", "quit", "q", "/exit", "/quit", "/clear", "/new", "/status")
CODEX_NOISE_PREFIXES = ("# AGENTS.md instructions", "# Files mentioned by the user")


def _codex_message_text(payload):
    parts = []
    for block in payload.get("content") or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _codex_user_prompt(text):
    """The typed prompt from a Codex user message, or None for injected context.

    Codex injects blocks such as <environment_context>, <recommended_plugins>,
    <user_action> and <turn_aborted> as user messages; those start with a tag
    and are not prompts. Attached images have leading <image ...> wrappers
    (with closing tags in newer rollouts), which are stripped from typed text.
    """
    stripped = text.lstrip()
    while CODEX_IMAGE_TAG_RE.match(stripped):
        stripped = CODEX_IMAGE_TAG_RE.sub("", stripped, count=1)
    if not stripped.strip() or stripped.startswith("<"):
        return None
    prompt = stripped.strip()
    if prompt.lower() in CODEX_NOISE_EXACT or prompt.startswith(CODEX_NOISE_PREFIXES):
        return None
    return prompt


def parse_codex_session(path):
    """Parse a Codex CLI rollout into the same shape as a Claude transcript.

    Scripted runs (``codex exec``) and spawned subagent threads are marked
    ``excluded`` so only interactive sessions reach the ledger.
    """
    prompts = []
    turns = []
    last_assistant = None
    cwd = None
    first_ts = None
    last_ts = None
    session_id = None
    excluded = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = rec.get("timestamp")
            if isinstance(ts, str) and ts:
                if first_ts is None or ts < first_ts:
                    first_ts = ts
                if last_ts is None or ts > last_ts:
                    last_ts = ts
            rtype = rec.get("type")
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rtype == "session_meta":
                session_id = payload.get("id") or payload.get("session_id") or session_id
                cwd = payload.get("cwd") or cwd
                source = payload.get("source")
                thread_source = payload.get("thread_source")
                if source == "exec" or payload.get("originator") == "codex_exec":
                    excluded = "codex exec run"
                elif isinstance(source, dict) or isinstance(thread_source, dict):
                    excluded = "codex subagent thread"
            elif rtype == "turn_context":
                cwd = cwd or payload.get("cwd")
            elif rtype == "response_item" and payload.get("type") == "message":
                role = payload.get("role")
                if role == "user":
                    prompt = _codex_user_prompt(_codex_message_text(payload))
                    if prompt and not is_noise_prompt(prompt):
                        prompts.append(prompt)
                        turns.append({"prompt": prompt, "assistant": None, "ts": ts})
                elif role == "assistant" and payload.get("channel") != "analysis":
                    text = _codex_message_text(payload).strip()
                    if text:
                        last_assistant = text
                        if turns:
                            turns[-1]["assistant"] = text
            elif rtype == "event_msg" and payload.get("type") == "task_complete":
                message = payload.get("last_agent_message")
                if isinstance(message, str) and message.strip():
                    last_assistant = message.strip()
                    if turns:
                        turns[-1]["assistant"] = last_assistant
    if not session_id:
        match = CODEX_ROLLOUT_RE.match(os.path.basename(path))
        session_id = match.group(1) if match else os.path.splitext(os.path.basename(path))[0]
    title = re.sub(r"\s+", " ", prompts[0]).strip()[:60] if prompts else "untitled"
    return {
        "tool": "codex",
        "session_id": session_id,
        "path": path,
        "prompts": prompts,
        "turns": turns,
        "last_assistant": last_assistant,
        "title": title,
        "cwd": cwd or os.getcwd(),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "excluded": excluded,
    }


def parse_claude_session(path):
    """Parse a Claude Code transcript into the bits the distiller needs."""
    prompts = []
    turns = []
    last_assistant = None
    ai_title = None
    custom_title = None
    cwd = None
    first_ts = None
    last_ts = None
    session_id = None
    headless = False
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            if rec.get("sessionId") and not session_id:
                session_id = rec["sessionId"]
            ts = rec.get("timestamp")
            if ts:
                if first_ts is None or ts < first_ts:
                    first_ts = ts
                if last_ts is None or ts > last_ts:
                    last_ts = ts
            if rec.get("cwd") and not cwd:
                cwd = rec["cwd"]
            # claude -p, run by a script or an agent, records an SDK entrypoint.
            if str(rec.get("entrypoint") or "").startswith("sdk"):
                headless = True
            if rtype == "ai-title":
                ai_title = rec.get("aiTitle") or ai_title
            elif rtype == "custom-title":
                custom_title = rec.get("customTitle") or custom_title
            elif rtype == "user":
                if rec.get("isMeta"):
                    continue
                msg = rec.get("message") or {}
                if msg.get("role") != "user":
                    continue
                text = extract_text_from_content(msg.get("content"))
                if text is None or not text.strip() or is_noise_prompt(text):
                    continue
                prompts.append(text.strip())
                turns.append({"prompt": text.strip(), "assistant": None, "ts": ts})
            elif rtype == "assistant":
                msg = rec.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):
                    texts = [
                        b.get("text", "")
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                    ]
                    if texts:
                        last_assistant = "\n".join(texts)
                        if turns:
                            turns[-1]["assistant"] = last_assistant
                elif isinstance(content, str) and content.strip():
                    last_assistant = content
                    if turns:
                        turns[-1]["assistant"] = last_assistant
    if not session_id:
        session_id = os.path.splitext(os.path.basename(path))[0]
    title = custom_title or ai_title
    if not title and prompts:
        title = re.sub(r"\s+", " ", prompts[0]).strip()[:60]
    if not title:
        title = "untitled"
    return {
        "tool": "claude",
        "session_id": session_id,
        "path": path,
        "prompts": prompts,
        "turns": turns,
        "last_assistant": last_assistant,
        "title": title,
        "cwd": cwd or os.getcwd(),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "excluded": None,
        "headless": headless,
    }


def _clip_excerpt_text(text, budget):
    """Keep both ends of a text field, including the marker within the cap."""
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    marker = "\n[... excerpt trimmed ...]\n"
    if budget <= len(marker):
        return text[:budget]
    remaining = budget - len(marker)
    head = int(remaining * 0.7)
    tail = remaining - head
    return text[:head] + marker + text[-tail:]


def local_day(ts):
    """The local calendar date (YYYY-MM-DD) of an ISO 8601 timestamp, or None."""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        when = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone()
    return when.date().isoformat()


def recent_days(turns, limit=MAX_DAY_LINES):
    """The newest local dates with a user turn, newest first."""
    return sorted({d for d in (local_day(t.get("ts")) for t in turns) if d}, reverse=True)[:limit]


def build_excerpt(info, max_chars):
    metadata = "cwd: %s\nstarted: %s\nlast activity: %s\n\n" % (
        info["cwd"], info["first_ts"] or "unknown", info["last_ts"] or "unknown")
    turns = info.get("turns")
    if turns is None:
        # Accept callers using the older parsed-info shape.
        turns = [{"prompt": p, "assistant": None} for p in info["prompts"]]
        if info.get("last_assistant"):
            if not turns:
                turns.append({"prompt": "", "assistant": None})
            turns[-1]["assistant"] = info["last_assistant"]

    # A day marker opens the first turn of each local day.
    markers, last = [], None
    for turn in turns:
        day = local_day(turn.get("ts"))
        markers.append("--- DAY %s ---\n" % day if day and day != last else "")
        last = day or last

    def block(index, prompt, response):
        return "%sUSER PROMPT %d:\n%s\nASSISTANT RESPONSE %d:\n%s\n\n" % (
            markers[index - 1], index, prompt, index, response)

    excerpt = metadata + "".join(
        block(i, t["prompt"], t["assistant"] or "[No response captured]")
        for i, t in enumerate(turns, 1))
    if len(excerpt) <= max_chars:
        return excerpt
    overhead = len(metadata) + sum(len(block(i, "", "")) for i in range(1, len(turns) + 1))
    if not turns or overhead >= max_chars:
        return _clip_excerpt_text(excerpt, max_chars)
    # Give every turn room for its outcome. Global head/tail truncation loses
    # completed work in the middle whenever the user asks a follow-up question.
    turn_budget = (max_chars - overhead) // len(turns)
    blocks = []
    for i, turn in enumerate(turns, 1):
        prompt = turn["prompt"]
        response = turn["assistant"] or "[No response captured]"
        prompt_budget = min(len(prompt), int(turn_budget * 0.3))
        response_budget = min(len(response), turn_budget - prompt_budget)
        prompt_budget = min(len(prompt), turn_budget - response_budget)
        blocks.append(block(i, _clip_excerpt_text(prompt, prompt_budget),
                            _clip_excerpt_text(response, response_budget)))
    return metadata + "".join(blocks)


# --- distillation ------------------------------------------------------------

def entry_date(info):
    ts = info["last_ts"] or info["first_ts"]
    if ts:
        return ts[:10]
    return datetime.date.today().isoformat()


def run_claude(prompt, cfg, timeout=DISTILL_TIMEOUT_SECONDS, thinking=True):
    """Run the configured distiller on ``prompt`` (stdin). Returns (text, error).

    No tools, built-in or MCP: the answer must come back as the reply text,
    and the transcripts in the prompt can carry untrusted instructions.
    ``thinking=False`` turns extended thinking off for long verbatim rewrites:
    thinking shares the output limit, and a reply that overflows it comes back
    split across turns, of which claude -p prints only the last.
    """
    os.makedirs(RUNS_DIR, exist_ok=True)
    if cfg.get("DISTILL_TOOL") == "codex":
        return _run_codex(prompt, cfg, timeout)
    env = None if thinking else dict(os.environ, MAX_THINKING_TOKENS="0")
    try:
        proc = subprocess.run(
            ["claude", "-p", "--model", cfg["MODEL"], "--tools", "", "--disallowedTools", "mcp__*"]
            + (["--safe-mode"] if cfg.get("CLAUDE_SAFE_MODE") == "1" else []),
            input=prompt,
            capture_output=True,
            text=True,
            cwd=RUNS_DIR,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        return None, "claude CLI not found on PATH"
    except subprocess.TimeoutExpired:
        return None, "claude -p timed out after %ds" % timeout
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[:200]
        return None, "claude exited %d: %s" % (proc.returncode, detail)
    out = proc.stdout.strip()
    if not out:
        return None, "claude returned empty output"
    return out, None


def _run_codex(prompt, cfg, timeout):
    """Distill with ``codex exec``.

    Ephemeral so the run leaves no rollout behind (a rollout would be swept
    as a session next time), read-only sandbox, and the answer is read from
    the last-message file because stdout carries Codex's own progress output.
    """
    fd, out_path = tempfile.mkstemp(dir=RUNS_DIR, prefix=".codex-distill.", suffix=".md")
    os.close(fd)
    argv = [
        "codex", "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only",
        "-c", 'model_reasoning_effort="%s"' % (cfg.get("CODEX_REASONING_EFFORT") or "low"),
        "-o", out_path,
    ]
    if cfg.get("CODEX_MODEL"):
        argv += ["-m", cfg["CODEX_MODEL"]]
    try:
        proc = subprocess.run(
            argv, input=prompt, capture_output=True, text=True, cwd=RUNS_DIR, timeout=timeout,
        )
    except FileNotFoundError:
        return None, "codex CLI not found on PATH"
    except subprocess.TimeoutExpired:
        return None, "codex exec timed out after %ds" % timeout
    finally:
        try:
            with open(out_path, encoding="utf-8") as fh:
                out = fh.read().strip()
        except OSError:
            out = ""
        try:
            os.unlink(out_path)
        except OSError:
            pass
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[-200:]
        return None, "codex exited %d: %s" % (proc.returncode, detail)
    if not out:
        return None, "codex returned empty output"
    return out, None


def strip_code_fence(text):
    """Remove one wrapping ``` fence if the model added it despite instructions."""
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    return t


def drop_preamble(text):
    """Drop chatter before the ledger header line ("I'll consolidate ...") and
    a code fence left open below it. Text without a header line is returned as is."""
    headers = "|".join(re.escape(h) for h in (LEDGER_HEADER,) + LEGACY_LEDGER_HEADERS)
    m = re.search(r"(?m)^(?:%s)[ \t]*$" % headers, text)
    if not m or m.start() == 0:
        return text
    t = text[m.start():].rstrip()
    if t.endswith("\n```"):
        t = t[:-4].rstrip()
    return t


def distill_session(info, cfg):
    """Return (entry_markdown, error).

    The model produces only the three content lines; the header and Resume
    line are built here from known metadata, so model formatting drift can
    never invalidate an entry. Tolerates a model that returns a full block
    anyway (its heading/Resume lines are discarded).
    """
    excerpt = build_excerpt(info, cfg["MAX_EXCERPT_CHARS"])
    sid = info["session_id"]
    days = recent_days(info.get("turns") or [])
    day_format = day_rule = ""
    if days:
        day_format = "- On YYYY-MM-DD: <one line: what was done or decided in this session that day>\n"
        day_rule = ('Write one "On" line for each of these days, newest first: %s. An "On" '
                    "line covers only the turns under that day's DAY marker.\n" % ", ".join(days))
    prompt = DISTILL_INSTRUCTIONS.format(excerpt=excerpt, day_format=day_format, day_rule=day_rule)
    out, err = run_claude(prompt, cfg)
    if err:
        return None, err
    out = strip_code_fence(out)
    fields, on_days, current = {}, {}, None
    for raw in out.splitlines():
        s = raw.strip()
        low = s.lower()
        if not s or s.startswith("#") or low.startswith(("- resume:", "resume:")):
            continue
        day_line = DAY_LINE_RE.match(s)
        if day_line:
            # A date the session has no turns on is invented; drop it and its continuation.
            current = None
            if day_line.group(1) in days:
                on_days[day_line.group(1)] = day_line.group(2).strip()
                current = (on_days, day_line.group(1))
            continue
        matched = False
        for key in ("Outcome", "Artifacts", "Open threads"):
            for pre in ("- %s:" % key.lower(), "* %s:" % key.lower(), "%s:" % key.lower()):
                if low.startswith(pre):
                    fields[key] = s[len(pre):].strip()
                    current = (fields, key)
                    matched = True
                    break
            if matched:
                break
        if not matched and current:
            bucket, key = current
            bucket[key] = (bucket[key] + " " + s.lstrip("-* ").strip()).strip()
    if not fields.get("Outcome"):
        return None, "malformed distill output (%r...)" % out[:80]
    project = os.path.basename(info["cwd"].rstrip(os.sep)) or info["cwd"]
    entry = "\n".join([
        "## %s | %s | %s | %s" % (entry_date(info), project, info["title"], sid[:8]),
        "- Outcome: %s" % fields["Outcome"],
        "- Artifacts: %s" % (fields.get("Artifacts") or "none"),
        "- Open threads: %s" % (fields.get("Open threads") or "none"),
    ] + (["- Started: headless (a script or an agent ran it; nobody typed in it)"] if info.get("headless") else [])
      + ["- On %s: %s" % (day, on_days[day]) for day in days if on_days.get(day)] + [
        "- Resume: `%s` (in %s)" % (resume_command(info), info["cwd"]),
    ])
    return entry, None


def resume_command(info):
    if info.get("tool") == "codex":
        return "codex resume %s" % info["session_id"]
    return "claude --resume %s" % info["session_id"]


# A summary sometimes quotes a credential the session was looking into. The
# post-sweep command usually commits the ledger, and a secret lint there rejects
# the whole file, so these shapes are reduced to a type and the last four
# characters before anything is written. The rules follow that kind of lint on
# purpose: a 32-hex value next to a credential word is reduced even when it is
# an ordinary identifier, because the lint would reject it either way.
# A prefix starts at a word boundary, or right after an escaped line break: in
# "\\nghp_..." the "n" is a letter, so no boundary is there.
_EDGE = r"(?:\b|(?<=\\[nrt]))"
SECRET_SHAPES = [
    (re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(_EDGE + r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}"), "GitHub token"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "GitHub token"),
    (re.compile(_EDGE + r"AT[ACB]TT[A-Za-z0-9_\-=]{15,}"), "Atlassian token"),
    (re.compile(_EDGE + r"ATBB[A-Za-z0-9]{15,}"), "Bitbucket app password"),
    (re.compile(_EDGE + r"xox[bpoas]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(_EDGE + r"sk-ant-[A-Za-z0-9_\-]{16,}"), "Anthropic key"),
    (re.compile(_EDGE + r"sk-[A-Za-z0-9_\-]{32,}"), "API key"),
    (re.compile(_EDGE + r"AIza[A-Za-z0-9_\-]{30,}"), "Google API key"),
    (re.compile(_EDGE + r"cfut_[A-Za-z0-9]{16,}"), "Cloudflare token"),
]
KEY_MARKER = "[private key material removed]"
URL_MARKER = "[credentials removed]"
# The end of a PEM or armor header. The label before it is read backwards from
# here, so its length has no bound, and the header's opening hyphens are
# optional: a summary line that starts with them loses them when the entry is
# assembled. The footer is read the same way.
KEY_BEGIN_RE = re.compile(r"PRIVATE KEY(?: BLOCK)?-{5,}")
KEY_END_RE = re.compile(r"-*END [A-Z0-9 ]{0,100}?PRIVATE KEY(?: BLOCK)?-*")
KEY_LABEL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ")
# Between two body lines: white space, an escaped line break, a Markdown quote mark.
KEY_GAP_RE = re.compile(r"(?:\s|\\+[nrt]|>)+")
KEY_RUN_RE = re.compile(r"(?:[A-Za-z0-9+/=]|\\/)+")  # "\/" is how JSON may write a slash
# A header line inside the block ("Proc-Type: 4,ENCRYPTED", "Version: GnuPG v2"):
# its words run to the end of the line, or to the first body line or the footer
# when the lines were joined into one. Both counts are capped so that a block
# is read in a bounded number of steps.
KEY_ATTR_RE = re.compile(r"(?:Proc-Type|DEK-Info|Version|Comment|MessageID|Hash|Charset):")
KEY_BLANK_RE = re.compile(r"[ \t]*")
KEY_WORD_RE = re.compile(r"\S+")
KEY_WORD_ESCAPED_RE = re.compile(r"(?:(?!\\+[nrt])\S)+")  # in a block whose line breaks are written "\\n"
KEY_ATTR_LINES = 8
KEY_ATTR_WORDS = 40
# With no footer after it, a run counts as a body line only when it looks like
# one: 20 characters or more, an upper-case letter and a digit or "+" among
# them, not all hex (a commit hash), and not running on into a path or a name
# (".", "_" or "-" and then a letter or digit). A full 64-character line of key
# material fails that about once in 170,000.
KEY_LINE_MIN = 20
KEY_UPPER_RE = re.compile(r"[A-Z]")
KEY_DIGIT_RE = re.compile(r"[0-9+]")
KEY_HEX_RE = re.compile(r"[0-9A-Fa-f]+")
KEY_NAME_RE = re.compile(r"[._\-][A-Za-z0-9]")
URL_START_RE = re.compile(r"(?<=[A-Za-z0-9]):(?:\\?/){2}")  # "://", or ":\/\/" as JSON may write it
URL_AUTH_END_RE = re.compile(r"[/?#]")
# host, host:port, [v6] or [v6]:port. A closing bracket or quote mark after the
# port ends the URL in running text ("(https://host:8443),").
URL_HOST_RE = re.compile(r"(?:\[[^\]]*\]|[^:]*)(?::0*[0-9]{0,5})?(?:(?<=[0-9\]])[)\]}>\"'`].*)?")
# The same user:password@ in a URL that is a query value, percent-encoded once.
URL_ENCODED_RE = re.compile(r"(?i)(%3A%2F%2F)((?:(?!%2F|%3F|%23|%40)[^\s/?#&@\\])*)(?=%40)")
URL_ENCODED_PAIR_RE = re.compile(r"(?i)(?:%3A|:).")
SPACE_RE = re.compile(r"\s")
# A 32-hex value, and a credential word with at most 40 characters after it.
# The word starts where a name part starts: after anything but a letter or a
# digit ("API_TOKEN", "x-api-key"), or at a capital inside a name ("accessToken").
# "tiktoken" does not hold one.
HEX_VALUE_RE = re.compile(r"(?i)(?<![0-9A-Za-z])[0-9a-f]{32}(?![0-9A-Za-z])")
HEX_WORD_RE = re.compile(
    r"(?:(?<![0-9A-Za-z])(?i:auth[_ -]?token|token|secret|password|passwd|api[_ -]?key)"
    r"|(?<=[0-9a-z])(?:Auth[_ -]?[Tt]oken|Token|Secret|Password|Passwd|Api[_ -]?[Kk]ey))"
    r"\b[^\n]{0,40}\Z")
HEX_REACH = 51  # the character before the longest credential word, the word, and the 40 characters
HEX_MARKER = "[32-hex secret ending %s]"
# What stands for the marker while the URL, key and token rules run: it holds
# no space, so a URL around it is still read as one URL.
HEX_HOLD = "\x01%s\x02"
HEX_HOLD_RE = re.compile("\x01([0-9A-Fa-f]{4})\x02")


def _scrub_urls(text):
    """Remove user:password@ from every URL; write an "@" that is not one as "%40".

    Each "://" is read the way RFC 3986 reads it: the authority runs to the
    first "/", "?" or "#", and what precedes its last "@" is the user and
    password. When no password is found there and the text after the host's
    colon is not a port number, that text is a password holding one of those
    three characters, and it runs to the next "@" (except in an ssh URL, where
    it is a path). Anything else has no credentials. A later "@" in such a URL
    is path or query text; in an http or https URL it is written "%40" when a
    colon precedes the first slash, because a lint reads host:port/path@ as
    user:password@. Every lookup only moves forward, so a long run without a
    space costs one pass.
    """
    out, done = [], 0          # text[:done] is in out
    gone = 0                   # where the credentials removed last stop
    run_end = -1               # where the run of non-space characters being read stops
    at_sign = -1               # the next "@" in that run, or run_end when it has none
    plain_from = plain_to = 0  # an "@" in text[plain_from:plain_to] is path or query text

    def copy(upto):
        nonlocal done
        lo, hi = max(done, plain_from), min(upto, plain_to)
        if lo < hi:
            out.extend((text[done:lo], text[lo:hi].replace("@", "%40"), text[hi:upto]))
        else:
            out.append(text[done:upto])
        done = upto

    for found in URL_START_RE.finditer(text):
        start = found.end()
        if found.start() < gone:
            continue  # inside credentials that are already removed
        if start > run_end:
            space = SPACE_RE.search(text, start)
            run_end = space.start() if space else len(text)
        stop = URL_AUTH_END_RE.search(text, start, run_end)
        auth_end = stop.start() if stop else run_end
        if stop and stop.group() == "/" and auth_end > start and text[auth_end - 1] == "\\":
            auth_end -= 1  # the backslash of a JSON "\/"
        if at_sign < start:
            at_sign = text.find("@", start, run_end)
            if at_sign < 0:
                at_sign = run_end
        host = start
        if at_sign < auth_end:
            split = text.rfind("@", start, auth_end)
            if 0 <= text.find(":", start, split) < split - 1:
                copy(start)
                out.append(URL_MARKER)
                done = gone = split
                plain_to = 0  # the marker holds a space, which ends the shape for every URL before it
                continue
            host = split + 1  # a user name alone
            at_sign = text.find("@", auth_end, run_end)
            if at_sign < 0:
                at_sign = run_end
        if at_sign == run_end:
            continue  # no "@" after the host, so nothing here reads as credentials
        scheme = text[max(0, found.start() - 5):found.start()]
        if not URL_HOST_RE.fullmatch(text, host, auth_end) and not scheme.lower().endswith("ssh"):
            # An ssh URL is often written scp-style ("ssh://git@host:org/repo.git@v1"), so
            # there the text after the colon is a path. Its password, when it has one, sits
            # before the "@" of the authority and is already removed above.
            copy(start)
            out.append(URL_MARKER)
            done = gone = at_sign
            plain_to = 0
            continue
        if plain_to == run_end or found.group() != "://":
            continue
        if not scheme.endswith(("http", "https")):
            continue  # the lint reads only http and https, in lower case; any other URL keeps its "@"
        slash = text.find("/", start, run_end)
        if text.find(":", start, run_end if slash < 0 else slash) >= 0:
            copy(auth_end)
            plain_from, plain_to = auth_end, run_end
    copy(len(text))
    return URL_ENCODED_RE.sub(
        lambda m: m.group(1) + URL_MARKER if URL_ENCODED_PAIR_RE.search(m.group(2)) else m.group(0),
        "".join(out))


def _is_key_line(text, start, end):
    return bool(end - start >= KEY_LINE_MIN and not KEY_NAME_RE.match(text, end)
                and KEY_UPPER_RE.search(text, start, end) and KEY_DIGIT_RE.search(text, start, end)
                and not KEY_HEX_RE.fullmatch(text, start, end))


def _key_attr_end(text, pos, word_re):
    """Where the header line whose name ends at pos stops."""
    for _ in range(KEY_ATTR_WORDS):
        here = KEY_BLANK_RE.match(text, pos).end()
        word = word_re.match(text, here)
        if not word or KEY_END_RE.match(text, here):
            break
        run = KEY_RUN_RE.match(text, here)
        if run and run.end() >= word.end() and _is_key_line(text, here, run.end()):
            break  # the first body line, when the lines were joined into one
        pos = word.end()
    return pos


def _key_block_end(text, pos):
    """Where the private key block whose header ends at pos stops.

    With a footer the block is everything up to it, whatever the width of the
    lines. Without one it ends after the last of the runs that look like body
    lines, read up to the first run that does not.
    """
    end, body, top = pos, True, KEY_ATTR_LINES  # top: header lines that may still follow
    # "C:\\keys" in a header line is a path, unless this block writes its line breaks as "\\n".
    word_re = KEY_WORD_ESCAPED_RE if text.startswith("\\", pos) else KEY_WORD_RE
    while True:
        gap = KEY_GAP_RE.match(text, pos)
        here = gap.end() if gap else pos
        foot = KEY_END_RE.match(text, here)
        if foot:
            return foot.end()
        item = KEY_ATTR_RE.match(text, here) if top else None
        if item:
            pos = _key_attr_end(text, item.end(), word_re)
            top -= 1
            continue
        item = KEY_RUN_RE.match(text, here)
        if not item:
            return end
        top = 0
        pos = item.end()
        body = body and _is_key_line(text, here, pos)
        if body:
            end = pos


def _key_spans(text):
    """(start, end) of each private key block in text: header, body and footer."""
    spans, floor, pos = [], 0, 0
    while True:
        tail = KEY_BEGIN_RE.search(text, pos)
        if not tail:
            return spans
        pos = tail.end()
        label = tail.start()
        while label > floor and text[label - 1] in KEY_LABEL:
            label -= 1
        start = text.find("BEGIN ", label, tail.start())
        if start < 0:
            continue
        while start > floor and text[start - 1] == "-":
            start -= 1
        floor = pos = _key_block_end(text, pos)
        spans.append((start, floor))


def _scrub_hex(text, written=HEX_MARKER):
    """Reduce each 32-hex value that follows a credential word on its line.

    One pass, left to right: the marker written for a value names the kind of
    value, so the next one ("old -> new") is next to a credential word too.
    The distance is always measured with the marker, also when a placeholder
    is written in its place.
    """
    out, done, seen = [], 0, ""  # seen: the last characters, as the reader will see them
    for value in HEX_VALUE_RE.finditer(text):
        seen = (seen + text[max(done, value.start() - HEX_REACH):value.start()])[-HEX_REACH:]
        piece = shown = value.group()
        if HEX_WORD_RE.search(seen):
            piece, shown = written % piece[-4:], HEX_MARKER % piece[-4:]
        out += [text[done:value.start()], piece]
        seen = (seen + shown)[-HEX_REACH:]
        done = value.end()
    return "".join(out) + text[done:]


def _scrub(text, keep_lines=False):
    # The hex rule measures a distance, and every marker changes distances. So it
    # runs here, on the text as the lint would measure it, and again at the end.
    # Text that already holds the placeholder's characters gets only the last pass.
    hold = "\x01" not in text and "\x02" not in text
    if hold:
        text = _scrub_hex(text, HEX_HOLD)
    # URLs before the token shapes: a token used as the user name goes with the whole
    # pair, and the marker a later rule would leave must not hide the password from this one.
    text = _scrub_urls(text)
    parts, done = [], 0
    for start, end in _key_spans(text):
        parts += [text[done:start], KEY_MARKER]
        if keep_lines:
            # One line per line of the block, none of them equal to the line it stands for.
            parts.append("\n\0" * text.count("\n", start, end))
        done = end
    text = "".join(parts) + text[done:]
    for pattern, label in SECRET_SHAPES:
        text = pattern.sub(lambda m, label=label: "[%s ending %s]" % (label, m.group(0)[-4:]), text)
    if hold:
        text = HEX_HOLD_RE.sub(lambda m: HEX_MARKER % m.group(1), text)
    return _scrub_hex(text)


def scrub_secrets(text):
    """Reduce token-shaped strings to their type and last four characters."""
    return _scrub(text)


def scrub_line_count(text):
    """How many lines of text a scrub changes or removes.

    Only a private key block spans lines, so the comparison runs against a
    scrub that keeps one line for each line of a removed block.
    """
    kept = _scrub(text, keep_lines=True).split("\n")
    return sum(1 for old, new in zip(text.split("\n"), kept) if old != new)


def write_ledger(ledger, body):
    ledger = os.path.realpath(ledger)  # write through a symlink, never replace it
    os.makedirs(os.path.dirname(os.path.abspath(ledger)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(ledger)), prefix=".ledger.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    if os.path.exists(ledger):
        shutil.copymode(ledger, tmp)  # the temporary file is private; the ledger may be shared
    os.replace(tmp, ledger)


def append_entry(cfg, entry):
    ledger = cfg["LEDGER_FILE"]
    if os.path.isfile(ledger):
        with open(ledger, encoding="utf-8") as fh:
            content = fh.read()
    else:
        content = ""
    if not content.strip():
        content = LEDGER_HEADER + "\n"
    lines = content.splitlines()
    insert_at = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("# "):
            insert_at = i + 1
            break
    new_lines = lines[:insert_at] + ["", entry.rstrip()] + lines[insert_at:]
    write_ledger(ledger, scrub_secrets("\n".join(new_lines).rstrip() + "\n"))


def has_new_activity(path, sid, state, min_new_prompts):
    """Decide whether a session needs (re)distilling, based on size/mtime."""
    try:
        st = os.stat(path)
    except OSError:
        return False, None
    prev = state.get(sid) or {}
    if st.st_size <= prev.get("last_size", -1) and st.st_mtime <= prev.get("last_mtime", -1):
        return False, st
    return True, st


def session_is_stale(info, cfg):
    """True when a never-seen session's last activity is past the backfill window."""
    max_age = cfg.get("BACKFILL_MAX_AGE_DAYS") or 0
    ts = info.get("last_ts") or info.get("first_ts")
    if max_age <= 0 or not ts:
        return False
    try:
        last = datetime.date.fromisoformat(ts[:10])
    except ValueError:
        return False
    return (datetime.date.today() - last).days > max_age


def process_one(sid, path, cfg, state, dry_run, force=False):
    """Distill one session and append its entry. Returns status string."""
    if session_is_excluded(path):
        return "excluded"
    fresh, st = has_new_activity(path, sid, state, cfg["MIN_NEW_PROMPTS"])
    if st is None:
        return "unchanged"
    if not fresh and not force:
        return "unchanged"
    info = parse_session(path)
    prev = state.get(sid) or {}
    if info.get("excluded"):
        if not dry_run:
            state[sid] = {"last_size": st.st_size, "last_mtime": st.st_mtime,
                          "excluded": info["excluded"], "prompt_count": 0}
            save_state(state)
        return "excluded"
    if not prev and not force and session_is_stale(info, cfg):
        if not dry_run:
            state[sid] = {"last_size": st.st_size, "last_mtime": st.st_mtime,
                          "stale": True, "prompt_count": len(info["prompts"])}
            save_state(state)
        return "stale"
    new_prompts = len(info["prompts"]) - prev.get("prompt_count", 0)
    if len(info["prompts"]) == 0:
        return "no-prompts"
    if not force and new_prompts < cfg["MIN_NEW_PROMPTS"]:
        return "below-min-prompts"
    if dry_run:
        print(
            "WOULD DISTILL %s %s | %s | %s | %d prompt(s), %d new"
            % (info.get("tool", "claude"), sid[:8], entry_date(info), info["title"][:60],
               len(info["prompts"]), new_prompts)
        )
        return "dry-run"
    entry, err = distill_session(info, cfg)
    if err:
        log("skip %s: %s" % (sid, err))
        return "failed"
    append_entry(cfg, entry)
    state[sid] = {
        "last_size": st.st_size,
        "last_mtime": st.st_mtime,
        "entries": prev.get("entries", 0) + 1,
        "prompt_count": len(info["prompts"]),
    }
    save_state(state)
    log("distilled %s -> %s" % (sid, cfg["LEDGER_FILE"]))
    return "distilled"


POST_SWEEP_TIMEOUT_SECONDS = 300


def run_post_sweep(cfg, what):
    """Run POST_SWEEP_CMD, if configured, after the ledger changed. Never raises.

    Returns the command's exit code, 0 when none is configured and 1 when it
    could not run or timed out.
    """
    cmd = (cfg.get("POST_SWEEP_CMD") or "").strip()
    if not cmd:
        return 0
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True,
            timeout=POST_SWEEP_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        log("post-sweep command timed out after %ds (%s)" % (POST_SWEEP_TIMEOUT_SECONDS, what))
        return 1
    except OSError as exc:
        log("post-sweep command could not run (%s): %s" % (what, exc))
        return 1
    tail = (proc.stdout + proc.stderr).strip().splitlines()
    log("post-sweep command exit %d after %s%s"
        % (proc.returncode, what, (": " + tail[-1][:200]) if tail else ""))
    return proc.returncode


# --- modes ---------------------------------------------------------------

def mode_sweep(cfg, dry_run):
    state = load_state()
    counts = {}
    for sid, path in find_sessions(cfg):
        status = process_one(sid, path, cfg, state, dry_run)
        counts[status] = counts.get(status, 0) + 1
    summary = ", ".join("%s=%d" % kv for kv in sorted(counts.items())) or "no sessions found"
    print("sweep: %s" % summary)
    if not dry_run:
        log("sweep done: %s" % summary)
        if counts.get("distilled"):
            run_post_sweep(cfg, "sweep")
        if counts.get("failed") and not counts.get("distilled"):
            # every distill attempt failed: exit non-zero so launchd records it
            die("sweep: all %d distill attempt(s) failed, see %s" % (counts["failed"], LOG_FILE))


def mode_seed(cfg, days, dry_run):
    state = load_state()
    cutoff = datetime.datetime.now().timestamp() - days * 86400
    candidates = []
    for sid, path in find_sessions(cfg):
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            candidates.append((st.st_mtime, sid, path))
    candidates.sort()  # oldest first so newest entries land on top
    counts = {}
    for _, sid, path in candidates:
        status = process_one(sid, path, cfg, state, dry_run, force=True)
        counts[status] = counts.get(status, 0) + 1
    summary = ", ".join("%s=%d" % kv for kv in sorted(counts.items())) or "no sessions in window"
    print("seed (last %d days): %s" % (days, summary))
    if not dry_run:
        log("seed done: %s" % summary)


def mode_session(cfg, arg, dry_run):
    path = resolve_session_arg(cfg, arg)
    name = os.path.basename(path)
    match = CODEX_ROLLOUT_RE.match(name)
    sid = match.group(1) if match else os.path.splitext(name)[0]
    state = load_state()
    status = process_one(sid, path, cfg, state, dry_run)
    print("session %s: %s" % (sid[:8], status))
    if status == "failed":
        sys.exit(1)


def split_entries(content):
    """The ledger's entry blocks (each starting with a '## ' heading), in file order."""
    return [b for b in re.split(r"(?m)^(?=## )", content) if b.startswith("## ")]


def restore_lost_entries(content, out, lost):
    """Append, verbatim, the original entries whose Resume ids the rewrite dropped.

    The consolidation model reliably loses a few entries when it rewrites a
    large ledger. Rather than discard the whole pass, keep its output and put
    the dropped entries back from the original file so no resume line is ever
    lost. Restored entries land at the bottom, out of date order.
    """
    restored = []
    covered = set()
    for block in split_entries(content):
        ids = set(RESUME_ID_RE.findall(block))
        if ids & lost and not ids <= covered:
            restored.append(block.rstrip() + "\n")
            covered |= ids
    if not restored:
        return out
    return out.rstrip() + "\n\n" + "\n".join(restored)


def mode_dream(cfg, dry_run):
    ledger = cfg["LEDGER_FILE"]
    if not os.path.isfile(ledger):
        print("dream: no ledger file at %s, nothing to do" % ledger)
        return
    with open(ledger, encoding="utf-8") as fh:
        content = fh.read()
    if not content.strip():
        print("dream: ledger is empty, nothing to do")
        return
    prompt = DREAM_INSTRUCTIONS.format(header=LEDGER_HEADER, ledger=content, max_days=MAX_DAY_LINES)
    if dry_run:
        entries = content.count("\n## ") + (1 if content.startswith("## ") else 0)
        print("dream dry-run: would consolidate %d entries in %s via %s" % (entries, ledger, cfg["MODEL"]))
        return
    out, err = run_claude(prompt, cfg, timeout=DREAM_TIMEOUT_SECONDS, thinking=False)
    if err:
        log("dream failed: %s" % err)
        die("dream failed: %s" % err)
    out = drop_preamble(strip_code_fence(out))
    if not out.startswith((LEDGER_HEADER,) + LEGACY_LEDGER_HEADERS) or "## " not in out:
        log("dream produced malformed output, ledger left untouched")
        die("dream output malformed, ledger left untouched")
    if "--resume" in content and "--resume" not in out:
        log("dream output lost all Resume lines, ledger left untouched")
        die("dream output lost Resume lines, ledger left untouched")
    lost = set(RESUME_ID_RE.findall(content)) - set(RESUME_ID_RE.findall(out))
    if lost:
        short = ", ".join(sorted(i[:8] for i in lost))
        out = restore_lost_entries(content, out, lost)
        still = lost - set(RESUME_ID_RE.findall(out))
        if still:
            log("dream output lost %d Resume id(s) that could not be restored (%s), ledger left untouched"
                % (len(still), ", ".join(sorted(i[:8] for i in still))))
            die("dream output lost %d Resume id(s): %s; ledger left untouched" % (len(still), short))
        log("dream output dropped %d entr%s (%s); restored verbatim at the bottom of the ledger"
            % (len(lost), "y" if len(lost) == 1 else "ies", short))
    shutil.copy2(ledger, ledger + ".bak")
    if scrub_secrets(content) != content:
        # The backup sits next to the ledger and is usually published with it.
        write_ledger(ledger + ".bak", scrub_secrets(content))
    write_ledger(ledger, scrub_secrets(out.rstrip() + "\n"))
    log("dream rewrote %s (backup at %s.bak)" % (ledger, ledger))
    run_post_sweep(cfg, "dream")
    print("dream: ledger consolidated, backup at %s.bak" % ledger)
    print("review the '## Promote to memory' section at the top of the ledger")


def mode_scrub(cfg, dry_run):
    """Reduce token shapes already in the ledger, then run the post-sweep command.

    The backup the dream pass leaves next to the ledger gets the same pass,
    because it is usually published with the ledger. The post-sweep command
    runs even when nothing changed, so a publish that failed after an earlier
    scrub can be retried. Returns the number of ledger lines changed (or that
    a dry run would change).
    """
    ledger = cfg["LEDGER_FILE"]
    if not os.path.isfile(ledger):
        print("scrub: no ledger file at %s, nothing to do" % ledger)
        return 0
    counts = []
    for path in (ledger, ledger + ".bak"):
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        cleaned = scrub_secrets(content)
        counts.append(scrub_line_count(content))
        if dry_run:
            print("scrub dry-run: would change %d line(s) in %s" % (counts[-1], path))
        elif cleaned != content:
            write_ledger(path, cleaned)
            log("scrub changed %d line(s) in %s" % (counts[-1], path))
    changed = counts[0]
    if dry_run:
        return changed
    print("scrub: changed %d line(s)%s" % (changed, ", and %d in the backup" % counts[1] if counts[1:] and counts[1] else ""))
    code = run_post_sweep(cfg, "scrub")
    if code:
        die("scrub: the post-sweep command exited %d, see %s" % (code, LOG_FILE))
    return changed


def main():
    ap = argparse.ArgumentParser(description="Claude Code session ledger")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--sweep", action="store_true")
    group.add_argument("--session", metavar="TRANSCRIPT_OR_ID")
    group.add_argument("--seed", action="store_true")
    group.add_argument("--dream", action="store_true")
    group.add_argument("--scrub", action="store_true")
    ap.add_argument("--days", type=int, default=14, help="window for --seed (default 14)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    global _ALERTS_ENABLED
    _ALERTS_ENABLED = bool(args.sweep or args.dream)
    cfg = load_config()
    if _ALERTS_ENABLED and not args.dry_run:
        replay_spool(cfg)

    if args.dry_run:
        locked = True  # no writes happen, no lock needed
    else:
        locked = acquire_lock()
    if not locked:
        if args.scrub:
            # A scrub is asked for by hand; stepping aside quietly would read as a clean ledger.
            die("scrub: another run holds the lock (%s), so nothing was changed; "
                "run it again when that run has ended" % LOCK_DIR)
        # another instance (hook vs cron) is running; exit quietly
        sys.exit(0)
    clean = False
    try:
        if args.sweep:
            mode_sweep(cfg, args.dry_run)
        elif args.session:
            mode_session(cfg, args.session, args.dry_run)
        elif args.seed:
            mode_seed(cfg, args.days, args.dry_run)
        elif args.dream:
            mode_dream(cfg, args.dry_run)
        elif args.scrub:
            mode_scrub(cfg, args.dry_run)
        clean = True  # die() and any exception skip this line
    finally:
        if not args.dry_run:
            release_lock()
        if _ALERTS_ENABLED and not args.dry_run:
            send_heartbeat(cfg)
            if clean:
                send_recovery(cfg)


if __name__ == "__main__":
    main()
