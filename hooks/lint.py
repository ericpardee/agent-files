#!/usr/bin/env python3
"""Public-repo guard: refuse a commit that would publish a secret, a home path,
or a private identifier. Runs as pre-commit (staged files), commit-msg
and pre-push (the commits being pushed).

Blocked: token shapes (AWS, GitHub, Slack, Anthropic, OpenAI, Google, private
keys, inline credential assignments), absolute home directories (/Users/<name>,
/home/<name>), a commit author other than `git config guard.authorEmail`, and
the words listed in hooks/blocked-words.txt (one regex per line,
case-insensitive; blocked-words.local.txt is the untracked, machine-local list
of private identifiers: employers, products, people, hosts; without that file
nothing can be committed or pushed). File names are checked too. As pre-push it
checks every commit being pushed: its added lines, message and addresses. LICENSE
is exempt from the word list. Append "lint-allow" to a line to exempt it.
"""
import functools
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALLOW = "lint-allow"
SHAPES = [
    (r"AKIA[0-9A-Z]{16}", "AWS access key"),
    (r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}", "GitHub token"),
    (r"github_pat_[A-Za-z0-9_]{20,}", "GitHub fine-grained PAT"),
    (r"\bxox[bpoas]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"\bsk-ant-[A-Za-z0-9_\-]{16,}", "Anthropic key"),
    (r"\bsk-[A-Za-z0-9_\-]{32,}", "OpenAI-style key"),
    (r"\bAIza[A-Za-z0-9_\-]{30,}", "Google API key"),
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key material"),
    (r"(?i)\b(?:password|passwd|secret|token|api_?key|client_secret)\b\s*[:=]\s*['\"]?[A-Za-z0-9+/_.\-]{16,}", "inline credential assignment"),
    (r"\b[A-Z0-9_]*(?:KEY|TOKEN|PASSWORD|SECRET)\s*=\s*['\"]?[A-Za-z0-9+/_.\-]{16,}", "env-style credential assignment"),
    (r"(?<![\w.])/(?:Users|home)/[A-Za-z0-9._-]+/", "absolute home path; use ~ or $HOME"),
]


EXEMPT = ("hooks/lint.py", "hooks/blocked-words.txt", "LICENSE")
NONE = "0" * 40


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, errors="replace", check=True).stdout


def local_list():
    """The private word list: beside this file, or in the main checkout when this is a linked worktree."""
    main = os.path.dirname(os.path.abspath(os.path.join(ROOT, git("rev-parse", "--git-common-dir").strip())))
    for root in (ROOT, main):
        path = os.path.join(root, "hooks", "blocked-words.local.txt")
        if os.path.isfile(path):
            return path
    return None


@functools.lru_cache(maxsize=1)
def blocked_words():
    pats = []
    for path in (os.path.join(ROOT, "hooks", "blocked-words.txt"), local_list()):
        if path and os.path.isfile(path):
            for raw in open(path, encoding="utf-8"):
                line = raw.strip()
                if line and not line.startswith("#"):
                    pats.append(line)
    return re.compile("(?i)(?:" + "|".join(pats) + ")") if pats else None


def scan(label, text, findings):
    words = blocked_words()
    for n, line in enumerate(text.split("\n"), 1):
        if ALLOW in line:
            continue
        for pat, what in SHAPES:
            if re.search(pat, line):
                findings.append(f"{label}:{n}: {what}")
                break
        if words and words.search(line):
            findings.append(f"{label}:{n}: blocked word (hooks/blocked-words.txt)")


def staged_files():
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [f for f in out.split("\0") if f]


def allowed_email(findings):
    want = subprocess.run(["git", "config", "--get", "guard.authorEmail"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    if not want:
        findings.append("guard.authorEmail is not set: git config guard.authorEmail <the address commits here may carry>")
    return want


def pushed(findings, remote_name):
    """Every commit a push would publish, from the ref lines git gives a pre-push hook on stdin."""
    want = allowed_email(findings)
    commits = []
    for line in sys.stdin:
        _, local, ref, remote = line.split()
        if local == NONE:
            continue
        known = remote != NONE and subprocess.run(["git", "cat-file", "-e", remote], cwd=ROOT, capture_output=True).returncode == 0
        commits += git("rev-list", local, *([f"^{remote}"] if known else ["--not", f"--remotes={remote_name}"])).split()
        scan("pushed name", ref, findings)
        if git("cat-file", "-t", local).strip() == "tag":
            tag = git("cat-file", "-p", local)
            scan(ref, tag, findings)
            if want and f"<{want}>" not in tag.split("\n\n", 1)[0]:
                findings.append(f"{ref}: tagger is not {want}")
    for c in dict.fromkeys(commits):
        short = c[:9]
        author, committer, body = git("show", "-s", "--format=%ae%x00%ce%x00%B", c).split("\0", 2)
        for who, got in (("author", author), ("committer", committer)):
            if want and got != want:
                findings.append(f"{short}: {who} is not {want}")
        scan(f"{short} message", body, findings)
        for rel in git("diff-tree", "--root", "-r", "-m", "--no-commit-id", "--name-only", "--no-renames", "--diff-filter=d", "-z", c).split("\0"):
            scan(f"{short} file name", rel, findings)
        rel, header = None, False
        for line in git("-c", "core.quotePath=false", "show", "--format=", "--no-ext-diff", "--no-color", "--text", "--no-renames",
                        "--src-prefix=a/", "--dst-prefix=b/", "-m", "-U0", c).split("\n"):
            if line.startswith("diff --git "):
                rel, header = None, True
            elif header and line.startswith("+++ "):
                rel = None if line == "+++ /dev/null" else line[6:].rstrip("\t")
            elif line.startswith("@@ "):
                header = False
            elif not header and line.startswith("+") and rel not in EXEMPT:
                scan(f"{short} {rel}", line[1:], findings)


def identity(findings):
    """The author and the committer of the commit being made must be the public address this repository is written under."""
    want = allowed_email(findings)
    if not want:
        return
    for who in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        got = subprocess.run(["git", "var", who], cwd=ROOT, capture_output=True, text=True).stdout
        if f"<{want}>" not in got:
            findings.append(f"{who[4:-6].lower()} is not {want}: this commit would publish another address")


def main():
    findings = []
    if not local_list():
        findings.append("hooks/blocked-words.local.txt is missing: without the private word list this guard cannot do its job")
    if len(sys.argv) == 3 and sys.argv[1] == "--message":
        scan("commit message", open(sys.argv[2], encoding="utf-8", errors="replace").read(), findings)
    elif sys.argv[1:2] == ["--push"]:
        pushed(findings, sys.argv[2] if len(sys.argv) > 2 else "origin")
    else:
        if len(sys.argv) == 1:
            identity(findings)
        files = staged_files()
        if len(sys.argv) == 2 and sys.argv[1] == "--all":
            files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\0")
            files = [f for f in files if f]
        for rel in files:
            scan("file name", rel, findings)
            if rel in EXEMPT:
                continue
            blob = subprocess.run(["git", "show", ":" + rel], cwd=ROOT, capture_output=True).stdout if "--all" not in sys.argv else open(os.path.join(ROOT, rel), "rb").read()
            if b"\0" in blob[:4096]:
                continue
            scan(rel, blob.decode("utf-8", errors="replace"), findings)
    for f in findings:
        print(f)
    if findings:
        print(f"\n{len(findings)} finding(s). This repository is public; fix before committing or pushing.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
