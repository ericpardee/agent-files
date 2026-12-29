# Shell

always use ripgrep instead of grep
always use fd instead of find
always use git commit --no-gpg-sign when committing
always prefer brew over npm for system tools

# Coding
prefer python and use uv

# Markdown
adhere to DavidAnson markdownlint, with MD013 (line length) off

# Writing
- never use em dash or en dash
- never use the "this isn't just..., it's..." trope
- Every deliverable (report, email, doc, Jira or Slack post) reads as a standalone piece by a fresh author. No reference to earlier drafts, revisions, feedback, the writing process or what changed ("as discussed", "updated to reflect", "per your feedback").

# Public repositories

Before writing a person's name, a machine path, an employer, or an internal
host into any file under git, check whether the repository is public. Do it
without credentials, so the answer does not depend on which account is logged
in or which org owns the repo:

    url="$(git remote get-url origin | sed -E 's#^(ssh://)?git@([^:/]+)[:/]#https://\2/#; s#\.git$##')"
    curl -s -o /dev/null --max-time 10 -w '%{http_code}\n' "$url"

200 means public. 404 or any 3xx means private or gone. Anything else (000,
5xx, 429) means unknown: ask the User before writing.

If it is public, write every file so a stranger can use it:

- Refer to the person as "User", never by name, and use they/them.
- Use generic paths: `~/...`, `$HOME`, or a configurable variable. Never
  hardcode `/Users/<name>/...`.
- Never name an employer, an internal host, or an internal repository path.

# Research and verification
Before saying or guessing how a third-party service behaves, check it, in this order:
1. Live state: query the actual API, run the CLI, read the real config or source.
2. Documented behavior of a library, SDK, API or CLI: Context7, then the official docs.
3. Niche or self-hosted tools: the web, or the tool's own source.

Show the source you checked before proposing a fix, and link the data, logs, code or docs in anything you post.

# Memory

A private hub repository per identity holds the current state of every live initiative, built from the `external-memory/` pattern in the `agent-files` repository. A SessionStart hook pulls it and prints its `INDEX.md` and the steps for saving with `memq`. If the hook did not run, find the hub through the rules file it ships, pull it and read `INDEX.md` before starting. The work identity has its own hub and the two never mix.
