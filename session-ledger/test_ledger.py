"""Tests for the session-ledger transcript parsing and discovery.

Run: cd session-ledger && uv run --with pytest pytest -q
"""
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ledger  # noqa: E402

CODEX_ID = "01a00000-0000-7000-8000-000000000001"


def _rollout(tmp_path, records, name=None, sid=CODEX_ID):
    day = tmp_path / "sessions" / "2026" / "09" / "06"
    day.mkdir(parents=True, exist_ok=True)
    path = day / (name or "rollout-2026-09-06T12-00-00-%s.jsonl" % sid)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def _meta(**over):
    payload = {"id": CODEX_ID, "cwd": "/Users/example/proj", "originator": "codex-tui",  # lint-allow: placeholder path
               "source": "cli", "thread_source": "user"}
    payload.update(over)
    return {"timestamp": "2026-09-07T02:00:00.000Z", "type": "session_meta", "payload": payload}


def _user(text):
    return {"timestamp": "2026-09-07T02:00:10.000Z", "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": text}]}}


def _assistant(text):
    return {"timestamp": "2026-09-07T02:41:00.000Z", "type": "response_item",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": text}]}}


def test_codex_rollout_parses_prompts_reply_cwd_and_id(tmp_path):
    path = _rollout(tmp_path, [
        _meta(),
        _user("<environment_context>\n<cwd>/x</cwd>\n</environment_context>"),
        _user("<recommended_plugins>\n- Airtable\n</recommended_plugins>"),
        _user("Fix the flaky broker test"),
        _assistant("Looking now."),
        _user('<image name=[Image #1] path="/tmp/a.png"> what is wrong here'),
        _assistant("The lock was missing; added it."),
        {"timestamp": "2026-09-07T02:42:00.000Z", "type": "event_msg",
         "payload": {"type": "task_complete", "last_agent_message": "Done: lock added, tests pass."}},
    ])
    info = ledger.parse_session(str(path))
    assert info["tool"] == "codex"
    assert info["session_id"] == CODEX_ID
    assert info["cwd"] == "/Users/example/proj"  # lint-allow: placeholder path
    assert info["prompts"] == ["Fix the flaky broker test", "what is wrong here"]
    assert info["last_assistant"] == "Done: lock added, tests pass."
    assert info["title"] == "Fix the flaky broker test"
    assert info["first_ts"].startswith("2026-09-07T02:00:00")
    assert info["excluded"] is None
    assert ledger.resume_command(info) == "codex resume " + CODEX_ID


@pytest.mark.parametrize("meta", [
    _meta(source="exec", originator="codex_exec"),
    _meta(source={"subagent": "review"}),
    _meta(thread_source={"subagent": {"thread_spawn": {"depth": 1}}}),
])
def test_scripted_and_subagent_codex_runs_are_excluded(tmp_path, meta):
    path = _rollout(tmp_path, [meta, _user("Review this branch"), _assistant("HIGH | x")])
    info = ledger.parse_session(str(path))
    assert info["excluded"]


def test_claude_transcript_still_parses(tmp_path):
    path = tmp_path / "abc.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        {"type": "user", "sessionId": "abc", "cwd": "/Users/example/repo", "timestamp": "2026-09-01T10:00:00Z",  # lint-allow: placeholder path
         "message": {"role": "user", "content": "add a test"}},
        {"type": "assistant", "timestamp": "2026-09-01T10:01:00Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Added."}]}},
    ]) + "\n")
    info = ledger.parse_session(str(path))
    assert info["tool"] == "claude"
    assert info["prompts"] == ["add a test"]
    assert ledger.resume_command(info) == "claude --resume abc"


def test_find_sessions_covers_both_layouts(tmp_path):
    projects = tmp_path / "projects" / "-Users-eric-repo"  # lint-allow: placeholder path
    projects.mkdir(parents=True)
    (projects / "claude-1.jsonl").write_text("{}\n")
    (projects / "subagents").mkdir()
    (projects / "subagents" / "sub.jsonl").write_text("{}\n")
    _rollout(tmp_path, [_meta()])
    cfg = {"PROJECTS_DIR": str(tmp_path / "projects"), "CODEX_SESSIONS_DIR": str(tmp_path / "sessions")}
    found = dict(ledger.find_sessions(cfg))
    assert set(found) == {"claude-1", CODEX_ID}
    assert found[CODEX_ID].endswith("rollout-2026-09-06T12-00-00-%s.jsonl" % CODEX_ID)


def test_codex_dir_defaults_and_none(monkeypatch, tmp_path):
    monkeypatch.setattr(ledger, "ENV_FILE", str(tmp_path / "nope.env"))
    monkeypatch.setenv("LEDGER_FILE", str(tmp_path / "l.md"))
    monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codexhome"))
    assert ledger.load_config()["CODEX_SESSIONS_DIR"] == str(tmp_path / "codexhome" / "sessions")
    monkeypatch.setenv("CODEX_SESSIONS_DIR", "none")
    assert ledger.load_config()["CODEX_SESSIONS_DIR"] == ""


def test_codex_distill_uses_an_ephemeral_read_only_exec(monkeypatch, tmp_path):
    calls = {}

    def fake_run(argv, **kwargs):
        calls["argv"] = argv
        out_path = argv[argv.index("-o") + 1]
        with open(out_path, "w") as fh:
            fh.write("- Outcome: it worked\n")

        class Proc:
            returncode = 0
            stdout = "codex progress noise"
            stderr = ""
        return Proc()

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    monkeypatch.setattr(ledger, "RUNS_DIR", str(tmp_path))
    cfg = {"DISTILL_TOOL": "codex", "CODEX_MODEL": "gpt-5.5", "CODEX_REASONING_EFFORT": "low"}
    out, err = ledger.run_claude("prompt", cfg)
    assert err is None and out == "- Outcome: it worked"
    argv = calls["argv"]
    assert argv[:2] == ["codex", "exec"]
    assert "--ephemeral" in argv and "read-only" in argv and "-m" in argv
    assert not [f for f in os.listdir(str(tmp_path)) if f.startswith(".codex-distill.")]


def test_codex_noise_prompts_are_not_prompts():
    for noise in ("exit", "/exit", "Q", "# AGENTS.md instructions for /Users/x\n<INSTRUCTIONS>",
                  "# Files mentioned by the user:\n## codex-clipboard-1.png"):
        assert ledger._codex_user_prompt(noise) is None
    assert ledger._codex_user_prompt("exit the loop early when the queue is empty") == (
        "exit the loop early when the queue is empty")


def test_never_seen_old_sessions_are_stale_unless_forced():
    import datetime as dt
    old = (dt.date.today() - dt.timedelta(days=45)).isoformat() + "T10:00:00Z"
    fresh = (dt.date.today() - dt.timedelta(days=2)).isoformat() + "T10:00:00Z"
    cfg = {"BACKFILL_MAX_AGE_DAYS": 30}
    assert ledger.session_is_stale({"last_ts": old}, cfg)
    assert not ledger.session_is_stale({"last_ts": fresh}, cfg)
    assert not ledger.session_is_stale({"last_ts": old}, {"BACKFILL_MAX_AGE_DAYS": 0})


def _assert_no_tools(argv):
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--disallowedTools") + 1] == "mcp__*"


def test_distill_runs_claude_without_tools_in_the_default_environment(tmp_path, monkeypatch):
    # The distiller only reads the prompt and answers; transcripts can carry
    # untrusted text, so the model gets no tools to act on it.
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))

        class Proc:
            returncode = 0
            stdout = "- Outcome: it worked"
            stderr = ""
        return Proc()

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    monkeypatch.setattr(ledger, "RUNS_DIR", str(tmp_path))
    out, err = ledger.run_claude("prompt", {"MODEL": "claude-sonnet-5-5"})
    assert err is None and out == "- Outcome: it worked"
    argv, kw = calls[0]
    _assert_no_tools(argv)
    assert kw.get("env") is None
    assert "--safe-mode" not in argv
    ledger.run_claude("prompt", {"MODEL": "claude-sonnet-5-5", "CLAUDE_SAFE_MODE": "1"})
    assert calls[1][0] == argv + ["--safe-mode"]


def test_codex_excerpt_keeps_completed_work_after_a_followup(tmp_path):
    delivered = "Created /tmp/research-report.md and delivered the analysis."
    path = _rollout(tmp_path, [
        _meta(), _user("Research the subject and write a report."),
        _assistant("Reading sources."), _assistant(delivered),
        {"type": "event_msg", "payload": {
            "type": "task_complete", "last_agent_message": delivered}},
        _user("Does shared memory work?"), _assistant("I can read the memory index."),
    ])
    excerpt = ledger.build_excerpt(ledger.parse_session(str(path)), 10000)
    assert delivered in excerpt
    assert excerpt.count(delivered) == 1
    assert "Reading sources." not in excerpt
    assert "I can read the memory index." in excerpt


def test_claude_excerpt_keeps_completed_work_after_a_followup(tmp_path):
    path = tmp_path / "abc.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        {"type": "user", "sessionId": "abc", "cwd": "/tmp/project",
         "message": {"role": "user", "content": "Create the report."}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Saved /tmp/report.md."}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "not a new user turn"}]}},
        {"type": "user", "message": {"role": "user", "content": "Can you read memory?"}},
        {"type": "assistant", "message": {"role": "assistant", "content": "Yes."}},
    ]) + "\n")
    excerpt = ledger.build_excerpt(ledger.parse_session(str(path)), 10000)
    assert "Saved /tmp/report.md." in excerpt
    assert "Can you read memory?" in excerpt
    assert "not a new user turn" not in excerpt


def test_excerpt_budget_preserves_each_turns_outcome(tmp_path):
    records = [_meta()]
    for n in range(3):
        records += [_user("request %d " % n + "context " * 2000),
                    _assistant("Delivered artifact-%d.md. " % n + "details " * 2000)]
    path = _rollout(tmp_path, records)
    excerpt = ledger.build_excerpt(ledger.parse_session(str(path)), 2400)
    assert len(excerpt) <= 2400
    for n in range(3):
        assert "Delivered artifact-%d.md." % n in excerpt


def test_codex_analysis_messages_do_not_replace_public_outcomes(tmp_path):
    analysis = _assistant("internal analysis sentinel")
    analysis["payload"]["channel"] = "analysis"
    path = _rollout(tmp_path, [_meta(), _user("Write a report."),
                             _assistant("Report delivered."), analysis])
    excerpt = ledger.build_excerpt(ledger.parse_session(str(path)), 10000)
    assert "Report delivered." in excerpt
    assert "internal analysis sentinel" not in excerpt


def test_codex_screenshot_wrappers_preserve_the_users_correction(tmp_path):
    prompt = ('<image name=[Image #1] path="/tmp/one.png">\n\n</image>\n'
              '<image name=[Image #2] path="/tmp/two.png">\n\n</image>\n'
              'The completed report is missing from memory.')
    path = _rollout(tmp_path, [_meta(), _user(prompt), _assistant("Saved its location.")])
    info = ledger.parse_session(str(path))
    assert info["prompts"] == ["The completed report is missing from memory."]
    assert "Saved its location." in ledger.build_excerpt(info, 10000)


def test_router_post_spools_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "SPOOL_FILE", str(tmp_path / "spool.jsonl"))
    def boom(req, timeout=10): raise OSError("down")
    monkeypatch.setattr(ledger.urllib.request, "urlopen", boom)
    cfg = {"ALERT_ROUTER_URL": "http://r:8650", "ALERT_ROUTER_TOKEN": "t", "INSTALL_LABEL": "mac-personal"}
    assert ledger.router_post(cfg, {"source": "session-ledger", "check": "mac-personal", "state": "fail", "detail": "x"}) is False
    lines = (tmp_path / "spool.jsonl").read_text().splitlines()
    assert len(lines) == 1 and '"check": "mac-personal"' in lines[0]


def test_replay_spool_sends_and_clears(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "SPOOL_FILE", str(tmp_path / "spool.jsonl"))
    (tmp_path / "spool.jsonl").write_text('{"source":"session-ledger","check":"a","state":"fail","detail":"old"}\n')
    sent = []
    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"{}"
    def ok(req, timeout=10): sent.append(req.full_url); return R()
    monkeypatch.setattr(ledger.urllib.request, "urlopen", ok)
    cfg = {"ALERT_ROUTER_URL": "http://r:8650", "ALERT_ROUTER_TOKEN": "t"}
    assert ledger.replay_spool(cfg) == 1
    assert sent == ["http://r:8650/event"] and not (tmp_path / "spool.jsonl").exists()


def test_notify_failure_prefers_router(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "_ALERTED", False)
    monkeypatch.setattr(ledger, "_ALERTS_ENABLED", True)
    monkeypatch.setattr(ledger, "ALERTED_MARKER", str(tmp_path / "alerted"))
    monkeypatch.setattr(ledger, "read_env_file", lambda: {"ALERT_ROUTER_URL": "http://r:8650", "ALERT_ROUTER_TOKEN": "t",
                                                            "PUSHOVER_APP_TOKEN": "pa", "PUSHOVER_USER_KEY": "pu"})
    calls = []
    monkeypatch.setattr(ledger, "router_post", lambda cfg, ev: calls.append(ev) or True)
    ledger.notify_failure("boom")
    assert calls and calls[0]["state"] == "fail" and calls[0]["source"] == "session-ledger"
    assert (tmp_path / "alerted").exists()


def _scheduled_sweep(tmp_path, monkeypatch, sweep, exits=False):
    """Run main() as the scheduled sweep with the router captured; return the events it posted."""
    cfg = {"ALERT_ROUTER_URL": "http://r:8650", "ALERT_ROUTER_TOKEN": "t", "INSTALL_LABEL": "mac-test"}
    monkeypatch.setattr(ledger, "_ALERTED", False)
    monkeypatch.setattr(ledger, "ALERTED_MARKER", str(tmp_path / "alerted"))
    monkeypatch.setattr(ledger, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(ledger, "read_env_file", lambda: dict(cfg))
    monkeypatch.setattr(ledger, "replay_spool", lambda cfg: 0)
    monkeypatch.setattr(ledger, "acquire_lock", lambda: True)
    monkeypatch.setattr(ledger, "release_lock", lambda: None)
    monkeypatch.setattr(ledger, "mode_sweep", sweep)
    monkeypatch.setattr(sys, "argv", ["ledger.py", "--sweep"])
    events = []
    monkeypatch.setattr(ledger, "router_post", lambda cfg, ev: events.append(ev) or True)
    if exits:
        with pytest.raises(SystemExit):
            ledger.main()
    else:
        ledger.main()
    return events


def _failing_sweep(cfg, dry_run):
    ledger.die("sweep: all 1 distill attempt(s) failed")


def test_clean_scheduled_run_closes_an_open_failure(tmp_path, monkeypatch):
    events = _scheduled_sweep(tmp_path, monkeypatch, lambda cfg, dry_run: None)
    recoveries = [e for e in events if e.get("kind") != "heartbeat" and e["state"] == "ok"]
    assert len(recoveries) == 1
    assert recoveries[0]["source"] == "session-ledger" and recoveries[0]["check"] == "mac-test"


def test_failed_scheduled_run_sends_no_recovery(tmp_path, monkeypatch):
    events = _scheduled_sweep(tmp_path, monkeypatch, _failing_sweep, exits=True)
    assert [e["state"] for e in events if e.get("kind") != "heartbeat"] == ["fail"]


def _claude_turns(tmp_path, stamped_prompts):
    """A Claude transcript with one user prompt and one reply per timestamp."""
    records = []
    for n, (ts, prompt) in enumerate(stamped_prompts):
        user = {"type": "user", "message": {"role": "user", "content": prompt}, "timestamp": ts}
        if n == 0:
            user.update(sessionId="abcdef12-0000-0000-0000-000000000000", cwd="/tmp/project")
        records += [user, {"type": "assistant", "timestamp": ts,
                           "message": {"role": "assistant", "content": [{"type": "text", "text": "Done: " + prompt}]}}]
    path = tmp_path / "abcdef12.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return ledger.parse_session(str(path))


@pytest.fixture
def pacific(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    import time
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_excerpt_marks_each_local_day(tmp_path, pacific):
    # Both prompts fall on 2026-10-11 in UTC; in Pacific time the first is the evening before.
    info = _claude_turns(tmp_path, [("2026-10-11T03:00:00.000Z", "Plan the benchmark runs"),
                                    ("2026-10-11T18:00:00.000Z", "Run them on the GPU")])
    excerpt = ledger.build_excerpt(info, 10000)
    assert excerpt.index("--- DAY 2026-10-10 ---") < excerpt.index("Plan the benchmark runs")
    assert excerpt.index("Plan the benchmark runs") < excerpt.index("--- DAY 2026-10-11 ---")
    assert excerpt.index("--- DAY 2026-10-11 ---") < excerpt.index("Run them on the GPU")
    assert excerpt.count("--- DAY") == 2


def test_distill_writes_an_on_line_for_each_recent_day(tmp_path, pacific, monkeypatch):
    stamps = ["2026-10-0%dT18:00:00.000Z" % d for d in (6, 7, 8, 9)]
    info = _claude_turns(tmp_path, [(ts, "step %d" % n) for n, ts in enumerate(stamps)])
    prompts = []
    reply = "\n".join([
        "- Outcome: Benchmarks ran.", "- Artifacts: none", "- Open threads: none",
        "- On 2026-10-09: Ran the GPU pass", "  and wrote the notes.",
        "- On 2026-10-08: Ran the CPU pass.",
        "- On 2026-10-12: Invented a day.", "  More invention.",
        "- On 2026-10-07: Set up the harness.",
        "- On 2026-10-06: Too old to keep.",
    ])
    monkeypatch.setattr(ledger, "run_claude", lambda prompt, cfg: (prompts.append(prompt), (reply, None))[1])
    entry, err = ledger.distill_session(info, {"MAX_EXCERPT_CHARS": 10000})
    assert err is None
    assert "2026-10-09, 2026-10-08, 2026-10-07" in prompts[0]
    assert "2026-10-06," not in prompts[0]
    lines = entry.splitlines()
    assert lines[3:7] == ["- Open threads: none",
                          "- On 2026-10-09: Ran the GPU pass and wrote the notes.",
                          "- On 2026-10-08: Ran the CPU pass.",
                          "- On 2026-10-07: Set up the harness."]
    assert lines[7].startswith("- Resume: ")
    assert "Invent" not in entry and "Too old" not in entry


def test_a_transcript_without_timestamps_gets_no_on_lines(tmp_path, monkeypatch):
    info = _claude_turns(tmp_path, [(None, "add a test")])
    prompts = []
    monkeypatch.setattr(ledger, "run_claude", lambda prompt, cfg: (prompts.append(prompt), ("- Outcome: Added.", None))[1])
    entry, err = ledger.distill_session(info, {"MAX_EXCERPT_CHARS": 10000})
    assert err is None
    assert "--- DAY" not in ledger.build_excerpt(info, 10000)
    assert "- On " not in prompts[0] and "- On " not in entry


def test_the_sweep_also_runs_in_the_evening():
    import plistlib
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "com.claude-session-ledger.nightly.plist"), "rb") as fh:
        times = plistlib.load(fh)["StartCalendarInterval"]
    assert {(t["Hour"], t["Minute"]) for t in times} == {(2, 30), (19, 30)}


def test_a_headless_session_says_nobody_typed_in_it(tmp_path, monkeypatch):
    # A dispatched subagent or a scripted probe (claude -p) records entrypoint "sdk-cli"; its first
    # prompt becomes the title, and a reader took "You are the spec coach..." for the user's own work.
    path = tmp_path / "agent.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        {"type": "user", "entrypoint": "sdk-cli", "sessionId": "feedbeef-0000-0000-0000-000000000000",
         "cwd": "/tmp/project", "timestamp": "2026-10-24T18:00:00.000Z",
         "message": {"role": "user", "content": "You are the spec coach for the epic."}},
        {"type": "assistant", "entrypoint": "sdk-cli", "timestamp": "2026-10-24T18:05:00.000Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Spec written."}]}}]) + "\n")
    info = ledger.parse_session(str(path))
    assert info["headless"] is True
    monkeypatch.setattr(ledger, "run_claude", lambda prompt, cfg: ("- Outcome: Spec written.", None))
    entry, err = ledger.distill_session(info, {"MAX_EXCERPT_CHARS": 10000})
    assert err is None
    assert "- Started: headless (a script or an agent ran it; nobody typed in it)" in entry.splitlines()


def test_a_typed_session_has_no_started_line(tmp_path, monkeypatch):
    info = _claude_turns(tmp_path, [("2026-10-24T18:00:00.000Z", "fix the alerting")])
    assert info["headless"] is False
    monkeypatch.setattr(ledger, "run_claude", lambda prompt, cfg: ("- Outcome: Fixed.", None))
    entry, _ = ledger.distill_session(info, {"MAX_EXCERPT_CHARS": 10000})
    assert "- Started:" not in entry


def test_the_default_excerpt_holds_a_long_session():
    assert int(ledger.DEFAULTS["MAX_EXCERPT_CHARS"]) >= 40000


# --- secret shapes -----------------------------------------------------------
# The sample values are assembled at run time so this file never holds a string
# with a real token shape.

def _aws_key(last4):
    return "AKIA" + "ABCDEFGHIJKL" + last4


def test_scrub_keeps_the_type_and_last_four_of_a_token_shape():
    key = _aws_key("5VEQ")
    out = ledger.scrub_secrets("asked whether the same access key (%s) exists" % key)
    assert key not in out
    assert "AWS access key ending 5VEQ" in out


def test_scrub_leaves_ordinary_ledger_text_alone():
    text = ("- Outcome: PR 275 merged at a08f8a0; token rotation is still open\n"
            "- Resume: `claude --resume 0025e872-0f67-4d20-a27e-f5241fc6c0ad` (in /srv/work)\n"
            "- Commit 3608df1906668405a0cf370b67056e1e2cf7dba3 on https://example.com/a/b")
    assert ledger.scrub_secrets(text) == text


def test_scrub_covers_tokens_urls_with_credentials_and_hex_secrets():
    gh = "ghp_" + "a" * 32 + "WXYZ"
    hex32 = "0123456789abcdef0123456789ab" + "cdef"
    text = "pushed with %s to https://bob:hunter2@example.com/x; auth token %s" % (gh, hex32)
    out = ledger.scrub_secrets(text)
    assert gh not in out and "hunter2" not in out and hex32 not in out
    assert "GitHub token ending WXYZ" in out
    assert "https://[credentials removed]@example.com/x" in out
    assert "32-hex secret ending cdef" in out


def test_scrub_is_idempotent():
    once = ledger.scrub_secrets("key %s" % _aws_key("1234"))
    assert ledger.scrub_secrets(once) == once


def test_append_entry_scrubs_the_new_entry_and_older_lines(tmp_path):
    path = tmp_path / "ledger.md"
    old_key = _aws_key("OLD1")
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | old | 11111111\n- Outcome: saw %s\n" % old_key)
    new_key = _aws_key("NEW2")
    ledger.append_entry({"LEDGER_FILE": str(path)},
                        "## 2026-01-02 | claude | new | 22222222\n- Outcome: tested %s" % new_key)
    body = path.read_text()
    assert old_key not in body and new_key not in body
    assert "ending OLD1" in body and "ending NEW2" in body


def test_scrub_mode_rewrites_the_ledger_and_runs_the_post_sweep_command(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    key = _aws_key("5VEQ")
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: saw %s\n" % key)
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    ran = []
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: ran.append(what))
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=False) == 1
    assert key not in path.read_text() and "ending 5VEQ" in path.read_text()
    assert ran == ["scrub"]


def test_scrub_mode_leaves_a_clean_ledger_untouched_but_still_publishes(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: nothing secret\n")
    before = path.stat().st_mtime_ns
    ran = []
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: ran.append(what))
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=False) == 0
    assert path.stat().st_mtime_ns == before
    assert ran == ["scrub"]  # a publish that failed after an earlier scrub can be retried


def test_scrub_dry_run_writes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    key = _aws_key("5VEQ")
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: saw %s\n" % key)
    ran = []
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: ran.append(what))
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=True) == 1
    assert key in path.read_text() and ran == []


def test_scrub_mode_fails_when_the_post_sweep_command_fails(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: saw %s\n" % _aws_key("5VEQ"))
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: 3)
    monkeypatch.setattr(ledger, "notify_failure", lambda msg: None)
    with pytest.raises(SystemExit) as exc:
        ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=False)
    assert exc.value.code == 1
    assert "ending 5VEQ" in path.read_text()  # the cleaned ledger is kept for the retry


def test_scrub_removes_a_whole_private_key_block():
    dashes = "-" * 5
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 3
    block = "%sBEGIN RSA PRIVATE KEY%s\n%s\n%s\n%sEND RSA PRIVATE KEY%s" % (dashes, dashes, body, body, dashes, dashes)
    out = ledger.scrub_secrets("- Outcome: found a key\n%s\n- Resume: later" % block)
    assert body not in out and "END RSA PRIVATE KEY" not in out
    assert "[private key material removed]" in out and "- Resume: later" in out
    escaped = "key %sBEGIN PRIVATE KEY%s\\n%s\\n%sEND PRIVATE KEY%s, then rotated" % (dashes, dashes, body, dashes, dashes)
    out = ledger.scrub_secrets(escaped)
    assert body not in out and out.endswith(", then rotated")


def test_scrub_covers_newer_github_token_formats():
    app = "ghs_" + "12345_" + "a" * 40 + "WXYZ"
    refresh = "ghr_" + "b" * 40 + "QRST"
    out = ledger.scrub_secrets("installation %s and refresh %s" % (app, refresh))
    assert app not in out and refresh not in out
    assert "GitHub token ending WXYZ" in out and "GitHub token ending QRST" in out


def test_scrub_removes_credentials_from_any_url_scheme():
    out = ledger.scrub_secrets("db postgresql://app:s3cretpw@example.com/app and https://:onlypw@example.com/api")
    assert "s3cretpw" not in out and "onlypw" not in out
    assert "postgresql://[credentials removed]@example.com/app" in out
    assert "https://[credentials removed]@example.com/api" in out


def test_scrub_removes_the_password_when_the_user_name_is_a_token():
    url = "https://%s:hunter2pw@example.com/x" % _aws_key("5VEQ")
    out = ledger.scrub_secrets("pushed to %s" % url)
    assert "hunter2pw" not in out and "AKIA" not in out
    assert "https://[credentials removed]@example.com/x" in out


def test_scrub_keeps_host_and_port_when_the_at_sign_is_in_the_path():
    out = ledger.scrub_secrets("see https://registry.example:8443/@team/pkg/@scope and http://localhost:3000/a")
    assert "https://registry.example:8443/%40team/pkg/%40scope" in out
    assert "http://localhost:3000/a" in out


def test_scrub_covers_env_style_names_and_rotations():
    old = "0123456789abcdef0123456789ab" + "aaaa"
    new = "fedcba9876543210fedcba987654" + "bbbb"
    third = "00112233445566778899aabbccdd" + "cccc"
    out = ledger.scrub_secrets("API_TOKEN=%s and REDIS_PASSWORD=%s" % (old, new))
    assert old not in out and new not in out
    out = ledger.scrub_secrets("token: %s -> %s -> %s" % (old, new, third))
    assert old not in out and new not in out and third not in out
    assert "ending aaaa" in out and "ending bbbb" in out and "ending cccc" in out


def test_scrub_reduces_a_token_that_follows_an_escaped_line_break():
    pat = "github_pat_" + "A1b2C3d4E5" * 3
    gh = "ghp_" + "a" * 32 + "WXYZ"
    ant = "sk-ant-" + "b" * 24 + "QRST"
    for esc in ("\\n", "\\r\\n", "\\t"):
        out = ledger.scrub_secrets("log%s%s%s%s%s%s end" % (esc, pat, esc, gh, esc, ant))
        assert pat not in out and gh not in out and ant not in out, esc
        assert out.count(" ending ") == 3 and out.endswith(" end")
    out = ledger.scrub_secrets("x" + pat)
    assert pat not in out and "GitHub token ending " in out  # no boundary before it, as in the lint
    slug = "risk-assessment-for-the-new-deployment-pipeline-v2"
    assert ledger.scrub_secrets(slug) == slug


def test_scrub_reduces_a_hex_value_whatever_the_markers_before_it_do_to_the_distance():
    hex32 = "0123456789abcdef0123456789ab" + "cdef"
    hex_lint = (r"(?i)\b(?:auth[_ -]?token|token|secret|password|passwd|api[_ -]?key)\b[^\n]{0,40}?"
                r"(?<![0-9A-Za-z])[0-9a-f]{32}(?![0-9A-Za-z])")
    longer = ["password for account %s is %s" % (_aws_key("5VEQ"), hex32),  # a marker longer than what it replaces
              "password https://bob:x@example.com/p %s" % hex32]
    shorter = "password: %s %s" % (_key_block(join=" "), hex32)             # a marker shorter than what it replaces
    assert all(re.search(hex_lint, text) for text in longer) and not re.search(hex_lint, shorter)
    for text in longer + [shorter]:
        out = ledger.scrub_secrets(text)
        assert hex32 not in out and "32-hex secret ending cdef" in out, text
        assert "AKIA" not in out and "bob:x" not in out and _BODY not in out
        assert not re.search(hex_lint, out)
        assert ledger.scrub_secrets(out) == out


def test_scrub_keeps_a_hex_value_after_a_word_that_only_ends_like_a_credential_word():
    hex32 = "0123456789abcdef0123456789ab" + "cdef"
    for word in ("tiktoken", "TIKTOKEN", "detoken", "mypassword2", "nosecret"):
        text = "%s checksum %s" % (word, hex32)
        assert ledger.scrub_secrets(text) == text, word
    for word in ("token", "API_TOKEN", "x-api-key", "accessToken", "clientSecret", "dbPassword", "myApiKey", "oauth_token"):
        out = ledger.scrub_secrets("%s=%s" % (word, hex32))
        assert out == "%s=[32-hex secret ending cdef]" % word, word


def test_scrub_reduces_a_long_run_of_hex_values_in_one_pass():
    values = ["%032x" % (n * 0x10001 + 7) for n in range(1, 121)]
    out = ledger.scrub_secrets("token: " + " ".join(values) + " done")
    assert not any(value in out for value in values)
    assert out.count("[32-hex secret ending ") == len(values) and out.endswith(" done")
    assert ledger.scrub_secrets(out) == out
    far = "token " + "x" * 41 + " " + values[0]
    assert ledger.scrub_secrets(far) == far  # more than 40 characters after the word


def test_writing_through_a_symlink_keeps_the_link(tmp_path):
    target = tmp_path / "real" / "ledger.md"
    target.parent.mkdir()
    target.write_text(ledger.LEDGER_HEADER + "\n")
    link = tmp_path / "ledger.md"
    link.symlink_to(target)
    ledger.append_entry({"LEDGER_FILE": str(link)}, "## 2026-01-02 | claude | new | 22222222\n- Outcome: ok")
    assert link.is_symlink()
    assert "22222222" in target.read_text()


# --- secret shapes: private keys in the forms an entry really holds ----------

_DASH = "-" * 5
_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC" * 2   # one 64-character body line
_LAST = "q83vEjRWeJA="                           # a short final body line
_URL_LINT = r"https?://[^/\s:]+:[^@\s]+@"        # the shape a secret lint reads as user:password@
_KEY_LINT = "%sBEGIN [A-Z ]*PRIVATE KEY%s" % (_DASH, _DASH)


def _key_block(label="RSA ", prefix="", join="\n", lines=3, footer=True):
    rows = ["%sBEGIN %sPRIVATE KEY%s" % (_DASH, label, _DASH)] + [_BODY] * lines + [_LAST]
    if footer:
        rows.append("%sEND %sPRIVATE KEY%s" % (_DASH, label, _DASH))
    return join.join(prefix + row for row in rows)


def test_scrub_removes_a_key_whose_header_and_footer_lost_their_opening_hyphens():
    text = "- Outcome: found BEGIN RSA PRIVATE KEY%s %s %s %s END RSA PRIVATE KEY%s in the repo" % (
        _DASH, _BODY, _BODY, _LAST, _DASH)
    assert ledger.scrub_secrets(text) == "- Outcome: found [private key material removed] in the repo"


def test_a_key_block_in_a_distilled_summary_never_reaches_the_ledger(tmp_path, monkeypatch):
    # Continuation lines lose their leading hyphens when the entry is assembled, so the header
    # and the footer reach the scrub without them.
    info = _claude_turns(tmp_path, [("2026-10-24T18:00:00.000Z", "why does the deploy fail")])
    reply = "- Outcome: The deploy key was pasted into the chat:\n%s\n- Artifacts: none" % _key_block("OPENSSH ")
    monkeypatch.setattr(ledger, "run_claude", lambda prompt, cfg: (reply, None))
    entry, err = ledger.distill_session(info, {"MAX_EXCERPT_CHARS": 10000})
    assert err is None and _BODY in entry
    path = tmp_path / "ledger.md"
    ledger.append_entry({"LEDGER_FILE": str(path)}, entry)
    body = path.read_text()
    assert _BODY not in body and _LAST not in body and "PRIVATE KEY" not in body
    assert "- Outcome: The deploy key was pasted into the chat: [private key material removed]" in body.splitlines()
    assert "- Artifacts: none" in body.splitlines()
    assert "- Resume: `claude --resume " in body


def test_scrub_removes_a_key_block_quoted_with_markdown_prefixes():
    for prefix in ("> ", ">", "> > ", "    "):
        text = "- Outcome: the key was\n%s\n- Resume: later" % _key_block("", prefix=prefix)
        out = ledger.scrub_secrets(text)
        assert _BODY not in out and _LAST not in out and "PRIVATE KEY" not in out, prefix
        assert out == "- Outcome: the key was\n%s[private key material removed]\n- Resume: later" % prefix


def test_scrub_removes_a_key_block_in_every_line_joining_an_entry_can_hold():
    for join in ("\n", " ", "\\n", "\\r\\n", "\r\n", "\\\\n"):
        text = "key %s, then rotated" % _key_block("EC ", join=join)
        assert ledger.scrub_secrets(text) == "key [private key material removed], then rotated", join


def test_scrub_removes_a_key_body_whose_slashes_are_json_escaped():
    body = _BODY[:30] + "\\/" + _BODY[30:50] + "\\/" + _BODY[50:]
    text = 'key "%sBEGIN PRIVATE KEY%s\\n%s\\n%s\\n%sEND PRIVATE KEY%s\\n" found' % (
        _DASH, _DASH, body, body, _DASH, _DASH)
    assert "\\/" in text and "\\n" in text
    assert ledger.scrub_secrets(text) == 'key "[private key material removed]\\n" found'


def test_scrub_removes_the_body_of_a_passphrase_protected_key():
    rows = ["%sBEGIN RSA PRIVATE KEY%s" % (_DASH, _DASH), "Proc-Type: 4,ENCRYPTED",
            "DEK-Info: AES-256-CBC,0123456789ABCDEF0123456789ABCDEF", "", _BODY, _BODY, _LAST,
            "%sEND RSA PRIVATE KEY%s" % (_DASH, _DASH)]
    for join in ("\n", " "):
        assert ledger.scrub_secrets("a\n%s\nb" % join.join(rows)) == "a\n[private key material removed]\nb"


def test_scrub_removes_an_armored_key_block_with_its_armor_headers():
    rows = ["%sBEGIN PGP PRIVATE KEY BLOCK%s" % (_DASH, _DASH), "Version: GnuPG v2.0.22 (GNU/Linux)",
            "Comment: exported for the deploy host", "", _BODY, _BODY, _LAST, "=Xy9Z",
            "%sEND PGP PRIVATE KEY BLOCK%s" % (_DASH, _DASH)]
    for join in ("\n", " ", "\\n"):
        out = ledger.scrub_secrets("a %s b" % join.join(rows))
        assert out == "a [private key material removed] b", join


def test_scrub_removes_an_armored_key_block_whatever_its_comment_says():
    footer = "%sEND PGP PRIVATE KEY BLOCK%s" % (_DASH, _DASH)
    for comment in ("AutomatedReleaseEngineering@example.com", "AutomatedReleaseEngineeringTeam",
                    "Build20261201ReleaseKeyForDeploy", "https://example.com/keys?id=0xA1B2C3D4E5F60718293A", "",
                    "exported from C:\\keys", "C:\\keys\\deploy (old)"):
        rows = ["%sBEGIN PGP PRIVATE KEY BLOCK%s" % (_DASH, _DASH), "Comment: %s" % comment, "", _BODY, _BODY, _LAST,
                "=Xy9Z", footer]
        for join in ("\n", " ", "\\n"):
            out = ledger.scrub_secrets("a %s b" % join.join(rows))
            assert out == "a [private key material removed] b", (comment, join)
        cut = ledger.scrub_secrets("a %s\n- Resume: later" % "\n".join(rows[:-3]))
        assert _BODY not in cut and cut.endswith("\n- Resume: later"), comment


def test_scrub_removes_a_whole_block_whatever_the_width_of_its_lines():
    for width in (16, 8, 19, 76):
        body = (_BODY * 4)[:128]
        rows = ["%sBEGIN PRIVATE KEY%s" % (_DASH, _DASH)]
        rows += [body[i:i + width] for i in range(0, len(body), width)]
        rows.append("%sEND PRIVATE KEY%s" % (_DASH, _DASH))
        for join in ("\n", " "):
            assert ledger.scrub_secrets("a\n%s\nb" % join.join(rows)) == "a\n[private key material removed]\nb", width


def test_scrub_keeps_a_path_or_a_name_that_follows_a_key_header():
    header = "%sBEGIN RSA PRIVATE KEY%s" % (_DASH, _DASH)
    for after in (" /etc/ssl/private/server.pem", " /etc/ssl/private/serverkey", " /srv/app/Project1/keys/server.pem",
                  " src/components/LoginFormContainer", " 3608DF1906668405A0CF370B67056E1E2CF7DBA3",
                  " AbstractSingletonProxyFactoryBean was renamed"):
        text = "- Artifacts: %s%s\n- Open threads: none" % (header, after)
        assert ledger.scrub_secrets(text) == "- Artifacts: [private key material removed]%s\n- Open threads: none" % after


def test_scrub_removes_a_key_header_whatever_the_length_of_its_label():
    for label in (" " * 150, "RSA " * 60, "X" * 101 + " "):
        text = "saw %sBEGIN %sPRIVATE KEY%s %s and stopped" % (_DASH, label, _DASH, _BODY)
        out = ledger.scrub_secrets(text)
        assert out == "saw [private key material removed] and stopped"
        assert not re.search(_KEY_LINT, out)


def test_scrub_removes_a_cut_off_key_line_that_ends_a_sentence():
    header = "%sBEGIN PRIVATE KEY%s" % (_DASH, _DASH)
    out = ledger.scrub_secrets("- Outcome: the log printed %s %s. It was rotated.\n- Artifacts: none" % (header, _BODY))
    assert out == "- Outcome: the log printed [private key material removed]. It was rotated.\n- Artifacts: none"


def test_scrub_keeps_prose_that_only_looks_like_a_key_header_line():
    header = "%sBEGIN PRIVATE KEY%s" % (_DASH, _DASH)
    text = "- Outcome: the lint flags %s Comment: tracked in the plan, Version: 2 of it shipped\n- Artifacts: none" % header
    assert ledger.scrub_secrets(text) == text.replace(header, "[private key material removed]")


def test_scrub_removes_a_key_block_that_has_no_footer_and_keeps_the_next_line():
    text = "- Outcome: the paste was cut off\n%s\n- Resume: later\n\n## 2026-01-02 | claude | next | 22222222\n" % (
        _key_block(footer=False, lines=4))
    out = ledger.scrub_secrets(text)
    assert _BODY not in out
    assert out.splitlines()[1] == "[private key material removed]"
    assert "- Resume: later" in out.splitlines() and "## 2026-01-02 | claude | next | 22222222" in out.splitlines()


def test_scrub_leaves_the_text_around_a_key_header_alone():
    header = "%sBEGIN PRIVATE KEY%s" % (_DASH, _DASH)
    footer = "%sEND PRIVATE KEY%s" % (_DASH, _DASH)
    sha = "3608df1906668405a0cf370b67056e1e2cf7dba3"
    text = ("- Outcome: the lint rejects a %s header in any file\n"
            "- Artifacts: commit %s %s\n"
            "- Open threads: none\n\n"
            "## 2026-01-02 | claude | next | 22222222\n"
            "- Outcome: a key sits between %s and %s\n" % (header, header, sha, header, footer))
    assert ledger.scrub_secrets(text) == (
        "- Outcome: the lint rejects a [private key material removed] header in any file\n"
        "- Artifacts: commit [private key material removed] %s\n"
        "- Open threads: none\n\n"
        "## 2026-01-02 | claude | next | 22222222\n"
        "- Outcome: a key sits between [private key material removed]\n" % sha)


# --- secret shapes: URL credentials ------------------------------------------

def test_scrub_removes_a_url_password_of_any_length():
    for password in ("x" * 513, "x" * 5000, "ab/cd?ef#" + "x" * 600):
        out = ledger.scrub_secrets("pushed to https://bob:%s@example.com/x and stopped" % password)
        assert out == "pushed to https://[credentials removed]@example.com/x and stopped"


def test_scrub_removes_the_credentials_of_a_url_nested_in_a_query_string():
    out = ledger.scrub_secrets("GET https://proxy.example:8443/fetch?url=https://app:hunter2pw@example.com/db ok")
    assert out == "GET https://proxy.example:8443/fetch?url=https://[credentials removed]@example.com/db ok"
    encoded = "https%3A%2F%2Fapp%3Ahunter2pw%40example.com%2Fdb"
    out = ledger.scrub_secrets("GET https://proxy.example:8443/fetch?url=%s ok" % encoded)
    assert out == "GET https://proxy.example:8443/fetch?url=https%3A%2F%2F[credentials removed]%40example.com%2Fdb ok"
    half = ledger.scrub_secrets("GET https://proxy.example:8443/fetch?url=https%3A%2F%2Fapp:hunter2pw%40example.com ok")
    assert half == "GET https://proxy.example:8443/fetch?url=https%3A%2F%2F[credentials removed]%40example.com ok"
    plain = "GET https://proxy.example:8443/fetch?url=https%3A%2F%2Fexample.com%2Fa%3Fmail%3Ddev%40example.com ok"
    assert ledger.scrub_secrets(plain) == plain


def test_scrub_removes_url_credentials_written_with_json_escaped_slashes():
    out = ledger.scrub_secrets('{"dsn":"https:\\/\\/bob:hunter2pw@example.com\\/x"}')
    assert out == '{"dsn":"https:\\/\\/[credentials removed]@example.com\\/x"}'


def test_scrub_removes_a_password_with_a_slash_after_a_user_name_with_an_at_sign():
    out = ledger.scrub_secrets("upload to ftp://bob@example.com:hun/ter2@example.com/site failed")
    assert out == "upload to ftp://[credentials removed]@example.com/site failed"
    plain = "clone ssh://git@github.com:org/repo.git or https://bob@example.com:8443/a"
    assert ledger.scrub_secrets(plain) == plain


def test_scrub_removes_a_password_whose_user_name_holds_a_quote_mark():
    for user in ("o'brien", 'o"brien', "o`brien", "o<brien", "o\\brien"):
        out = ledger.scrub_secrets("db https://%s:hunter2pw@example.com/db ok" % user)
        assert out == "db https://[credentials removed]@example.com/db ok", user


def test_scrub_keeps_both_urls_of_adjacent_markdown_links():
    text = "[web](https://host.example:8443),[repo](ssh://git@github.com/org/repo)"
    out = ledger.scrub_secrets(text)
    assert out == "[web](https://host.example:8443),[repo](ssh://git%40github.com/org/repo)"
    assert not re.search(_URL_LINT, out)
    for closer in (")", "]", ">", '"', "'", "`"):
        text = "see <https://host.example:8443%s and dev@example.com" % closer
        assert ledger.scrub_secrets(text) == text
        text = "[a](https://host.example:8443%s,[b](https://example.com/dev@example.com)" % closer
        assert ledger.scrub_secrets(text) == text.replace("@", "%40")


def test_scrub_rewrites_an_at_sign_only_in_the_urls_a_lint_would_reject():
    text = ("ssh://proxy.example:22/fetch?url=ssh://git@github.com/org/repo and "
            "docker://registry.example:5000/img@sha256:0a1b and file://C:/work/a@b and "
            "redis://cache.example:6379/0?client=a@b and https:\\/\\/host.example:8443\\/@scope")
    assert ledger.scrub_secrets(text) == text
    assert not re.search(_URL_LINT, text)


def test_scrub_keeps_an_ssh_url_written_with_a_colon_before_its_path():
    text = ("pip install git+ssh://git@github.com:org/repo.git@v1 and "
            "git clone ssh://github.com:org/repo.git@main and rsync+ssh://backup.example:data/dir@snap")
    assert ledger.scrub_secrets(text) == text
    out = ledger.scrub_secrets("ssh://bob:hunter2pw@example.com:2222/x and sftp://bob:pa/ss@example.com/x")
    assert out == "ssh://[credentials removed]@example.com:2222/x and sftp://[credentials removed]@example.com/x"


def test_scrub_removes_a_percent_encoded_password_whose_user_name_holds_a_quote_mark():
    for user in ("o'brien", 'o"brien', "o`brien", "o<brien>"):
        out = ledger.scrub_secrets("GET https://proxy.example/fetch?url=https%%3A%%2F%%2F%s%%3Ahunter2pw%%40example.com ok" % user)
        assert out == "GET https://proxy.example/fetch?url=https%3A%2F%2F[credentials removed]%40example.com ok", user


def test_scrub_rewrites_an_at_sign_only_for_the_lower_case_schemes_the_lint_reads():
    text = "HTTPS://registry.example:8443/@team/pkg and Http://localhost:3000/@me"
    assert ledger.scrub_secrets(text) == text
    assert not re.search(_URL_LINT, text)
    assert ledger.scrub_secrets(text.lower()) == text.lower().replace("@", "%40")


def test_scrub_removes_a_url_password_when_a_hex_value_sits_in_the_same_url():
    hex32 = "0123456789abcdef0123456789ab" + "cdef"
    out = ledger.scrub_secrets("db https://token-%s:hunter2pw@example.com/x ok" % hex32)
    assert out == "db https://[credentials removed]@example.com/x ok"
    out = ledger.scrub_secrets("password https://bob:%s@example.com/x ok" % hex32)
    assert out == "password https://[credentials removed]@example.com/x ok"
    out = ledger.scrub_secrets("secret=%s&next=https://bob:hunter2pw@example.com/x" % hex32)
    assert out == "secret=[32-hex secret ending cdef]&next=https://[credentials removed]@example.com/x"
    out = ledger.scrub_secrets("token at https://host.example:8443/%s@x ok" % hex32)
    assert out == "token at https://host.example:8443/[32-hex secret ending cdef]%40x ok"
    assert not re.search(_URL_LINT, out)
    odd = "kept \x01abcd\x02 as it is, token %s" % hex32  # control characters the scrub uses as a placeholder
    assert ledger.scrub_secrets(odd) == "kept \x01abcd\x02 as it is, token [32-hex secret ending cdef]"


def test_scrub_keeps_a_url_whose_port_is_written_with_leading_zeros():
    text = "redis://cache.example:006379/0?client=a@b and https://host.example:0008443/x"
    assert ledger.scrub_secrets(text) == text
    out = ledger.scrub_secrets("https://bob:1234567/x@example.com")
    assert out == "https://[credentials removed]@example.com"  # seven digits are no port


def test_scrub_reads_a_url_that_starts_where_another_authority_ends():
    out = ledger.scrub_secrets("via https://relay.example://bob:hunter2pw@example.com/x")
    assert out == "via https://relay.example://[credentials removed]@example.com/x"


def test_scrub_keeps_an_ipv6_host_port_and_path():
    out = ledger.scrub_secrets("see https://[::1]:8443/docs/@scope and http://[2001:db8::1]:3000/a and https://[::1]/@x")
    assert out == "see https://[::1]:8443/docs/%40scope and http://[2001:db8::1]:3000/a and https://[::1]/%40x"
    out = ledger.scrub_secrets("db postgresql://app:hunter2pw@[::1]:5432/app")
    assert out == "db postgresql://[credentials removed]@[::1]:5432/app"


def test_scrub_leaves_urls_without_a_password_alone():
    text = ("clone ssh://git@github.com/org/repo.git or git@github.com:org/repo.git, "
            "see https://example.com/@scope/pkg and https://medium.example/@name/post?ref=a@b "
            "and http://localhost:3000/a and https://example.com:8443/a/b?x=1#frag "
            "and https://bob@example.com/x and file:///tmp/a@b")
    assert ledger.scrub_secrets(text) == text


def test_scrub_output_never_keeps_the_shape_a_lint_reads_as_url_credentials():
    samples = [
        "https://bob:hunter2@example.com/x",
        "https://bob:pa/ss@example.com/x",
        "https://bob:p@ss@example.com/x",
        "https://registry.example:8443/@team/pkg/@scope",
        "https://[::1]:8443/docs/@scope",
        "https://proxy.example:8443/fetch?url=https://app:hunter2pw@example.com/db",
        "https://proxy.example:8443/fetch?url=ssh://git@github.com/org/repo",
        "https://example.com?next=a:b@c",
        "https://bob@example.com:8443/@scope",
        '{"url":"http://localhost:3000","mail":"dev@example.com"}',
        "https://a.example:1/x@y?u=https://u:hunter2pw@example.com/z@w",
    ]
    for sample in samples:
        out = ledger.scrub_secrets(sample)
        assert not re.search(_URL_LINT, out), sample
        assert "hunter2" not in out and "pa/ss" not in out and "p@ss" not in out, sample
        assert ledger.scrub_secrets(out) == out, sample
    assert ledger.scrub_secrets(samples[7]) == "https://example.com?next=a:b%40c"
    assert ledger.scrub_secrets(samples[8]) == "https://bob@example.com:8443/%40scope"
    assert ledger.scrub_secrets(samples[9]) == '{"url":"http://[credentials removed]@example.com"}'


def test_scrub_is_idempotent_and_lint_clean_on_generated_text():
    import random
    rng = random.Random(20261201)
    header = "%sBEGIN RSA PRIVATE KEY%s" % (_DASH, _DASH)
    parts = ["https://", "x://", "ssh://", "a", "bob", ":", "@", "/", "?", "#", " ", "\n", "8443", "[::1]", '"', "%40",
             "pw", "host.example", header, header[5:], "%sEND RSA PRIVATE KEY%s" % (_DASH, _DASH), "END RSA PRIVATE KEY",
             _DASH, _BODY, _LAST, "\\n", "> ", "Proc-Type: 4,ENCRYPTED", _aws_key("5VEQ"), "token ", "0123456789abcdef" * 2]
    for _ in range(3000):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(1, 14)))
        out = ledger.scrub_secrets(text)
        assert ledger.scrub_secrets(out) == out, repr(text)
        assert not re.search(_URL_LINT, out), repr(text)
        assert not re.search(_KEY_LINT, out), repr(text)
        assert out.count("\n") <= text.count("\n")


def test_scrub_stays_fast_on_long_unbroken_text():
    import time
    n = 200000
    header = "%sBEGIN RSA PRIVATE KEY%s" % (_DASH, _DASH)
    cases = [
        "a://b:c/" * (n // 8),                      # many URLs in one run, no @
        "https://h:1/" * (n // 12) + "@x",          # many host:port URLs before one @
        "https://bob:" + "x" * n + "@example.com",  # one very long password
        "a." * (n // 2),                            # scheme characters with no scheme
        "-" * n,
        "BEGIN " * (n // 6),
        header * (n // len(header)),
        (header + " " + "A" * 30 + " ") * (n // 60),
        header + " " + "ab " * (n // 3),
        (header + " ab" * 40 + " ") * (n // 150),
        ("BEGIN " * 30 + "PRIVATE KEY" + _DASH + " ") * (n // 200),
        "PRIVATE KEY " * (n // 12) + _DASH,
        "token: " + " ".join("%032x" % i for i in range(n // 33)),
        ("Comment: " + header + "\n") * (n // 10),
        (header + "\n" + "Comment: a b c\n" * 20) * (n // 400),
        "token " * (n // 6) + "0123456789abcdef" * 2,
        "@" * n,
        "://" * (n // 3),
    ]
    start = time.monotonic()
    for case in cases:
        out = ledger.scrub_secrets(case)
        assert ledger.scrub_secrets(out) == out
    assert time.monotonic() - start < 20


# --- scrub mode --------------------------------------------------------------

def test_scrub_counts_each_line_of_a_removed_block_once(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    tail = "".join("\n## 2026-01-%02d | claude | t | 0000000%d\n- Outcome: nothing secret\n" % (d, d) for d in range(2, 9))
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-09 | claude | x | 11111111\n- Outcome: the key was\n"
                    + _key_block() + "\n- Resume: later\n\n## 2026-01-08 | claude | y | 22222222\n- Outcome: saw "
                    + _aws_key("5VEQ") + "\n" + tail)
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: 0)
    before = path.read_text()
    block_lines = _key_block().count("\n") + 1
    assert ledger.scrub_line_count(before) == block_lines + 1
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=True) == block_lines + 1
    assert path.read_text() == before
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=False) == block_lines + 1
    after = path.read_text()
    assert len(before.splitlines()) - len(after.splitlines()) == block_lines - 1
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=True) == 0


def test_scrub_mode_also_scrubs_the_backup_the_dream_pass_left(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    backup = tmp_path / "ledger.md.bak"
    key = _aws_key("5VEQ")
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: nothing secret\n")
    backup.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: saw %s\n" % key)
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    ran = []
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: ran.append(what))
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=True) == 0
    assert key in backup.read_text() and ran == []
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=False) == 0
    assert key not in backup.read_text() and "ending 5VEQ" in backup.read_text()
    assert ran == ["scrub"]


def test_a_ledger_write_keeps_the_mode_of_the_file(tmp_path, monkeypatch):
    path = tmp_path / "ledger.md"
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: saw %s\n" % _aws_key("5VEQ"))
    os.chmod(path, 0o640)
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: 0)
    assert ledger.mode_scrub({"LEDGER_FILE": str(path)}, dry_run=False) == 1
    assert os.stat(path).st_mode & 0o777 == 0o640
    ledger.append_entry({"LEDGER_FILE": str(path)}, "## 2026-01-02 | claude | new | 22222222\n- Outcome: ok")
    assert os.stat(path).st_mode & 0o777 == 0o640 and "22222222" in path.read_text()


def _run_main(monkeypatch, tmp_path, ledger_path, *argv):
    monkeypatch.setenv("LEDGER_FILE", str(ledger_path))
    monkeypatch.delenv("POST_SWEEP_CMD", raising=False)
    monkeypatch.setattr(ledger, "ENV_FILE", str(tmp_path / "no-env-file"))
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(ledger, "LOCK_DIR", str(tmp_path / "lock"))
    monkeypatch.setattr(ledger, "SPOOL_FILE", str(tmp_path / "spool"))
    monkeypatch.setattr(ledger, "_ALERTS_ENABLED", False)
    monkeypatch.setattr(sys, "argv", ["ledger.py"] + list(argv))
    with pytest.raises(SystemExit) as exc:
        ledger.main()
    return exc.value.code


def test_scrub_fails_when_another_run_holds_the_lock(tmp_path, monkeypatch, capsys):
    path = tmp_path / "ledger.md"
    key = _aws_key("5VEQ")
    path.write_text(ledger.LEDGER_HEADER + "\n\n## 2026-01-01 | claude | x | 11111111\n- Outcome: saw %s\n" % key)
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "pid").write_text(str(os.getpid()))   # a live holder
    assert _run_main(monkeypatch, tmp_path, path, "--scrub") == 1
    assert key in path.read_text()                # nothing was changed
    assert "lock" in capsys.readouterr().err
    assert lock.is_dir()                          # the other run's lock is left in place
    # The session hook still steps aside quietly when it meets the lock: the sweep catches up later.
    monkeypatch.setattr(ledger, "mode_session", lambda cfg, arg, dry_run: pytest.fail("ran without the lock"))
    assert _run_main(monkeypatch, tmp_path, path, "--session", "abcdef12") == 0


# --- the weekly clean-up -------------------------------------------------------

def _sid(n):
    return "%08x-0000-4000-8000-000000000000" % n


def _entry(day, n, threads="none", tool="claude --resume", text="did it", more=()):
    ids = [n] + list(more)
    return "\n".join(["## %s | proj | session %d | %s" % (day, n, _sid(n)[:8]),
                      "- Outcome: %s" % text, "- Artifacts: none", "- Open threads: %s" % threads,
                      "- On %s: %s" % (day[:10], text)]
                     + ["- Resume: `%s %s` (in ~/proj)" % (tool, _sid(i)) for i in ids])


def _ledger(*blocks):
    return "\n\n".join((ledger.LEDGER_HEADER,) + blocks) + "\n"


@pytest.fixture
def dream(tmp_path, monkeypatch):
    """Run the weekly pass on a ledger with a canned model reply; returns what it left behind."""
    class Dream:
        path = tmp_path / "vault" / "ledger.md"
        history = tmp_path / "vault" / "ledger-history.md"
        backups = tmp_path / "backups"
        prompts, posted = [], []

        def run(self, content=None, reply='{"promote": [], "closed": []}', err=None, before_reply=None):
            if content is not None:
                self.path.write_text(content)

            def fake(prompt, cfg, timeout=None, thinking=True):
                assert not thinking  # it shares the output limit, and a cut-off reply is useless
                self.prompts.append(prompt)
                if before_reply:
                    before_reply()
                return (None, err) if err else (reply if isinstance(reply, str) else next(reply), None)
            monkeypatch.setattr(ledger, "run_claude", fake)
            ledger.mode_dream({"LEDGER_FILE": str(self.path), "MODEL": "m"}, dry_run=False)
            return self.path.read_text()

    d = Dream()
    d.prompts, d.posted = [], []
    d.path.parent.mkdir()
    monkeypatch.setattr(ledger, "BACKUP_DIR", str(d.backups))
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(ledger, "run_post_sweep", lambda cfg, what: d.posted.append(what))
    return d


def test_cleanup_keeps_the_newest_entry_of_a_session_and_moves_the_rest(dream):
    new, mid, old = _entry("2026-12-03", 1, text="third"), _entry("2026-12-02", 1), _entry("2026-12-01", 1, text="first")
    other = _entry("2026-12-02", 2)
    out = dream.run(_ledger(new, mid, other, old))
    assert ledger.split_entries(out)[1:] == [new, other]
    assert ledger.split_entries(dream.history.read_text()) == [mid, old]


def test_cleanup_covers_codex_sessions(dream):
    # A rewrite once dropped every Codex entry unnoticed: the check read only "claude --resume".
    new, old = _entry("2026-12-03", 1, tool="codex resume"), _entry("2026-12-01", 1, tool="codex resume")
    alone = _entry("2026-11-01", 2, tool="codex resume")
    out = dream.run(_ledger(new, old, alone))
    assert ledger.ledger_ids(out) == {_sid(1), _sid(2)}
    assert ledger.split_entries(dream.history.read_text()) == [old]


def test_an_entry_of_several_sessions_stays_until_each_has_a_newer_one(dream):
    merged = _entry("2026-10-27/28", 1, more=[2])
    out = dream.run(_ledger(_entry("2026-12-01", 1), merged))
    assert merged in ledger.split_entries(out)
    out = dream.run(_ledger(_entry("2026-12-02", 2), _entry("2026-12-01", 1), merged))
    assert merged not in ledger.split_entries(out) and merged in dream.history.read_text()


def test_a_merged_entry_does_not_hide_an_entry_of_one_of_its_sessions(dream):
    # Its date is that of its newest session, so the other sessions' own entries can be newer than it.
    merged, own = _entry("2026-10-28", 1, more=[2]), _entry("2026-10-27", 2)
    assert ledger.split_entries(dream.run(_ledger(merged, own)))[1:] == [merged, own]


def test_an_entry_with_a_resume_command_without_a_full_id_stays(dream):
    odd = _entry("2026-12-01", 1) + "\n- Resume: `claude --resume abc`"
    spaced = _entry("2026-12-01", 1) + "\n- Resume: `codex  resume \t%s`" % _sid(2)
    unread = _entry("2026-12-01", 1) + "\n- Resume: `claude --resume` in ~/proj"
    out = dream.run(_ledger(_entry("2026-12-02", 1), odd, spaced, unread))
    assert {odd, spaced, unread} <= set(ledger.split_entries(out)) and not dream.history.exists()


def test_an_entry_without_a_date_replaces_nothing(dream):
    undated = _entry("2026-12-04", 1).replace("## 2026-12-04", "## undated")
    dated = _entry("2026-12-03", 1)
    assert dated in ledger.split_entries(dream.run(_ledger(_entry("2026-12-04", 2), undated, dated)))


def test_an_empty_heading_does_not_stop_the_run(dream):
    out = dream.run(_ledger(_entry("2026-12-02", 1), "## \n\ntext", _entry("2026-12-01", 1)))
    assert "## \n\ntext" in out and dream.run() == out


def test_a_session_id_quoted_in_the_text_does_not_cover_that_session(dream):
    quoting = _entry("2026-12-03", 1, text="picked up `claude --resume %s`" % _sid(2))
    quoted = _entry("2026-12-01", 2)
    assert quoted in ledger.split_entries(dream.run(_ledger(quoting, quoted)))


def test_cleanup_sorts_by_date_and_puts_the_promote_list_first(dream):
    a, b, c = _entry("2026-10-01", 1), _entry("2026-10-27/28", 2), _entry("2026-10-27", 3)
    undated = "## a heading without a date\n- Outcome: kept"
    promote = ledger.PROMOTE_HEADING + "\n\n- none"
    out = dream.run(_ledger(a, undated, promote, c, b))
    assert ledger.split_entries(out) == [promote, b, c, a, undated]
    assert out.startswith(ledger.LEDGER_HEADER + "\n\n" + ledger.PROMOTE_HEADING)
    assert not dream.history.exists()


def test_text_above_the_first_heading_stays(dream):
    content = "# My ledger\n\nA note.\n\n" + _entry("2026-12-01", 1) + "\n"
    assert dream.run(content).startswith("# My ledger\n\nA note.\n\n## Promote to memory")


def test_a_second_run_changes_nothing_and_adds_nothing_to_the_history(dream):
    out = dream.run(_ledger(_entry("2026-12-02", 1), _entry("2026-12-01", 1)))
    history = dream.history.read_text()
    assert dream.run() == out and dream.history.read_text() == history


def test_nothing_is_written_when_a_session_or_an_entry_would_be_lost(dream, monkeypatch):
    keep, gone = _entry("2026-12-02", 1), _entry("2026-12-01", 2, tool="codex resume")
    content = _ledger(keep, gone)
    for removed in ([], [gone]):  # dropped silently; moved although it is the session's only entry
        monkeypatch.setattr(ledger, "consolidate", lambda c, removed=removed: (_ledger(keep), removed))
        with pytest.raises(SystemExit) as exc:
            dream.run(content)
        assert exc.value.code == 1
        assert dream.path.read_text() == content and not dream.history.exists() and not dream.backups.exists()


def test_a_ledger_that_changed_under_the_run_is_left_alone(dream):
    content = _ledger(_entry("2026-12-02", 1), _entry("2026-12-01", 1))
    dream.path.write_text(content + "\nedited\n")
    with pytest.raises(SystemExit):
        ledger.rewrite_ledger(str(dream.path), content, *ledger.consolidate(content))
    assert dream.path.read_text() == content + "\nedited\n"


def test_an_entry_added_while_the_model_was_answering_survives(dream):
    late = _entry("2026-12-05", 9)
    out = dream.run(_ledger(_entry("2026-12-01", 1)),
                    before_reply=lambda: ledger.append_entry({"LEDGER_FILE": str(dream.path)}, late))
    assert late in ledger.split_entries(out)


def test_the_model_sets_the_promote_list_and_closes_a_proven_thread(dream):
    done = _entry("2026-12-03", 1, text="merged PR 12 and deployed it")
    waiting = _entry("2026-12-01", 2, threads="PR 12 waits for review; verify production")
    old_list = ledger.PROMOTE_HEADING + "\n\n- an old fact"
    out = dream.run(_ledger(old_list, done, waiting), reply="```json\n" + json.dumps({
        "promote": ["- a new\nfact"], "closed": [
            {"entry": "E2", "thread": "PR 12 waits for review", "by": "E1", "quote": "merged PR 12 and deployed it"}]}) + "\n```")
    assert ledger.split_entries(out)[0] == ledger.PROMOTE_HEADING + "\n\n- a new fact"
    struck = "~~PR 12 waits for review~~ (done, see 2026-12-03 %s); verify production" % _sid(1)[:8]
    assert ledger.split_entries(out)[2] == waiting.replace("PR 12 waits for review; verify production", struck)
    assert ledger.split_entries(dream.history.read_text()) == [old_list, waiting]
    assert "an old fact" in dream.prompts[0]


def _closing(**over):
    return dict({"entry": "E2", "thread": "deploy PR 12", "by": "E1", "quote": "merged PR 12 and deployed it"}, **over)


@pytest.mark.parametrize("item", [
    _closing(quote="words that are not there"), _closing(quote="merged PR"), _closing(quote="x" * 301),
    _closing(quote="merged PR 12 and deployed it\n- Artifacts: none"),
    _closing(thread="deploy PR 99"), _closing(thread=""), _closing(thread="- Open threads: deploy PR 12"),
    _closing(thread="twice"), _closing(thread="old thing"), _closing(thread="deploy PR 1"), _closing(thread="none yet"),
    _closing(thread="ship v1.2"), _closing(thread="PR 12"),
    _closing(quote="deployed PR 12 in November"), _closing(quote="only the outcome says so"),
    _closing(entry="E1", by="E2", thread="PR 13 waits", quote="started on the PR"),
    _closing(by="E2", quote="started on the PR"), _closing(by="E9"), _closing(by="E0"),
    _closing(entry=2), _closing(thread=None), {"entry": "E2", "by": "E1"}, "E2",
])
def test_a_closing_the_entries_do_not_prove_is_ignored(dream, item):
    content = _ledger(_entry("2026-12-03", 1, threads="PR 13 waits", text="merged PR 12 and deployed it")
                      .replace("- Artifacts:", "  only the outcome says so\n- Artifacts:")
                      + "\n- On 2026-11-30: deployed PR 12 in November",
                      _entry("2026-12-01", 2, threads="deploy PR 12; twice; twice; ~~a; old thing~~ (done); none yet; ship v1.2.1",
                             text="started on the PR"))
    out = dream.run(content, reply=json.dumps({"promote": [], "closed": [item]}))
    assert ledger.split_entries(out)[1:] == ledger.split_entries(content)


def test_several_threads_of_one_entry_can_be_marked(dream):
    content = _ledger(_entry("2026-12-03", 1, text="merged PR 12 and deployed it"),
                      _entry("2026-12-01", 2, threads="merge PR 12; deploy PR 12; tell Sam"))
    reply = {"promote": [], "closed": [_closing(thread="merge PR 12"), _closing(), _closing()]}
    out = dream.run(content, reply=json.dumps(reply))
    done = "(done, see 2026-12-03 %s)" % _sid(1)[:8]
    assert "- Open threads: ~~merge PR 12~~ %s; ~~deploy PR 12~~ %s; tell Sam\n" % (done, done) in out


def test_an_outcome_proves_a_thread_only_in_an_entry_without_dated_lines(dream):
    old = _entry("2026-12-01", 2, threads="deploy PR 12.")
    proof = _entry("2026-12-03", 1, text="merged PR 12 and deployed it")
    reply = json.dumps({"promote": [], "closed": [_closing()]})
    day = "- On 2026-12-03: merged PR 12 and deployed it"
    assert "~~deploy PR 12~~" in dream.run(_ledger(proof.replace(day + "\n", ""), old), reply=reply)
    assert "~~" not in dream.run(_ledger(proof.replace(day, "- On 2026-12-03: wrote it up"), old), reply=reply)


def test_an_entry_that_changed_while_the_model_was_answering_is_not_marked(dream):
    content = _ledger(_entry("2026-12-03", 1, text="merged PR 12 and deployed it"), _entry("2026-12-01", 2, threads="deploy PR 12"))
    out = dream.run(content, reply=json.dumps({"promote": [], "closed": [_closing()]}),
                    before_reply=lambda: dream.path.write_text(dream.path.read_text().replace("and deployed it", "and undid it")))
    assert "~~" not in out


def test_a_run_marks_a_limited_number_of_threads(dream, monkeypatch):
    monkeypatch.setattr(ledger, "MAX_CLOSED", 1)
    content = _ledger(_entry("2026-12-03", 1, text="merged PR 12 and deployed it"),
                      _entry("2026-12-01", 2, threads="merge PR 12; deploy PR 12"))
    out = dream.run(content, reply=json.dumps({"promote": [], "closed": [_closing(thread="merge PR 12"), _closing()]}))
    assert out.count("~~") == 2


@pytest.mark.parametrize("reply", [
    "", "I could not do that.", "[]", "{", '{"promote": []}', '{"promote": "x", "closed": []}',
    '{"promote": [1], "closed": []}', json.dumps({"promote": ["x"] * 10, "closed": []}),
    json.dumps({"promote": ["x" * 501], "closed": []}),
])
def test_a_refused_reply_keeps_the_cleanup_and_the_old_list_and_exits_1(dream, reply):
    promote = ledger.PROMOTE_HEADING + "\n\n- an old fact"
    new, old = _entry("2026-12-02", 1), _entry("2026-12-01", 1)
    with pytest.raises(SystemExit) as exc:
        dream.run(_ledger(new, promote, old), reply=reply)
    assert exc.value.code == 1 and dream.posted == ["dream"] and len(dream.prompts) == 2
    assert ledger.split_entries(dream.path.read_text()) == [promote, new]


def test_a_malformed_reply_is_asked_for_again(dream):
    replies = iter(['{"promote": ["a "quoted" fact"], "closed": []}', '{"promote": ["a fact"], "closed": []}'])
    out = dream.run(_ledger(_entry("2026-12-02", 1)), reply=replies)
    assert ledger.split_entries(out)[0].endswith("- a fact") and len(dream.prompts) == 2


def test_a_failed_model_call_keeps_the_cleanup(dream):
    new, old = _entry("2026-12-02", 1), _entry("2026-12-01", 1)
    with pytest.raises(SystemExit):
        dream.run(_ledger(new, old), err="claude -p timed out after 900s")
    assert ledger.split_entries(dream.path.read_text()) == [new] and dream.posted == ["dream"]
    assert len(dream.prompts) == 1  # a timeout or a usage limit is not retried


def test_the_prompt_stays_bounded_and_shows_the_newest_entries(monkeypatch):
    monkeypatch.setattr(ledger, "DREAM_INPUT_CHARS", 2000)
    blocks = [_entry("2026-12-%02d" % (28 - n), n, threads="t%d {x}" % n) for n in range(28)]
    prompt, shown = ledger.dream_prompt(_ledger(*blocks))
    assert shown == blocks[:len(shown)] and 0 < len(shown) < 28
    assert len(prompt) < 2000 + len(ledger.DREAM_INSTRUCTIONS) + 100
    assert "E1 2026-12-28" in prompt and "t0 {x}" in prompt and "--resume" not in prompt


def test_cleanup_keeps_dated_backups_outside_the_ledger_folder(dream, monkeypatch):
    dream.backups.mkdir()
    for n in range(10, 20):
        (dream.backups / ("ledger.md.202611%d-033000" % n)).write_text("old")
    (dream.backups / "ledger.md.notes").write_text("mine")
    monkeypatch.setattr(ledger, "KEEP_BACKUPS", 3)
    content = _ledger(_entry("2026-12-02", 1, text="saw " + _aws_key("5VEQ")), _entry("2026-12-01", 1))
    out = dream.run(content)
    names = sorted(os.listdir(dream.backups))
    assert len(names) == 4 and "ledger.md.notes" in names
    saved = "".join((dream.backups / n).read_text() for n in names)
    assert "ending 5VEQ" in out and _aws_key("5VEQ") not in out + saved + dream.history.read_text()
    assert sorted(os.listdir(dream.path.parent)) == ["ledger-history.md", "ledger.md"]


def test_dream_dry_run_writes_nothing(dream, capsys):
    content = _ledger(_entry("2026-12-02", 1), _entry("2026-12-01", 1))
    dream.path.write_text(content)
    ledger.mode_dream({"LEDGER_FILE": str(dream.path), "MODEL": "m"}, dry_run=True)
    assert "would move 1 of 2 entries" in capsys.readouterr().out
    assert dream.path.read_text() == content and os.listdir(dream.path.parent) == ["ledger.md"]


def test_scrub_mode_also_scrubs_the_history(dream):
    dream.path.write_text(_ledger(_entry("2026-12-02", 1)))
    dream.history.write_text(ledger.HISTORY_HEADER + "\n" + _entry("2026-12-01", 1, text="saw " + _aws_key("5VEQ")) + "\n")
    ledger.mode_scrub({"LEDGER_FILE": str(dream.path)}, dry_run=False)
    assert "ending 5VEQ" in dream.history.read_text() and _aws_key("5VEQ") not in dream.history.read_text()


def test_dream_waits_for_the_lock_and_then_fails_aloud(tmp_path, monkeypatch, capsys):
    path = tmp_path / "ledger.md"
    path.write_text(_ledger(_entry("2026-12-02", 1), _entry("2026-12-01", 1)))
    (tmp_path / "lock").mkdir()
    slept = []
    monkeypatch.setattr(ledger.time, "sleep", slept.append)
    monkeypatch.setattr(ledger.time, "monotonic", lambda: 20.0 * len(slept))
    assert _run_main(monkeypatch, tmp_path, path, "--dream") == 1
    assert len(slept) == ledger.LOCK_WAIT_SECONDS // 20 and "held the lock" in capsys.readouterr().err
    assert path.read_text().count("## 2026") == 2


def test_a_sweep_keeps_its_lock_fresh(tmp_path, monkeypatch):
    # A lock is broken after two hours, and a sweep with many sessions can take longer than that.
    monkeypatch.setattr(ledger, "LOCK_DIR", str(tmp_path / "lock"))
    monkeypatch.setattr(ledger, "LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(ledger, "save_state", lambda state: None)
    monkeypatch.setattr(ledger, "distill_session", lambda info, cfg: (_entry("2026-12-01", 1), None))
    assert ledger.acquire_lock()
    os.utime(tmp_path / "lock", (0, 0))
    path = _rollout(tmp_path, [_meta(), _user("Fix the flaky broker test"), _assistant("Done.")])
    cfg = {"LEDGER_FILE": str(tmp_path / "ledger.md"), "MIN_NEW_PROMPTS": 1, "BACKFILL_MAX_AGE_DAYS": 0}
    assert ledger.process_one(CODEX_ID, str(path), cfg, {}, dry_run=False) == "distilled"
    assert not ledger.acquire_lock()
