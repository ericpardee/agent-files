---
name: gmail-draft
description: Use when creating or updating a Gmail draft from the terminal - builds the draft with the gws CLI so paragraphs never hard-wrap (text and HTML parts), threads replies, updates a draft in place, and turns "- " lines into bullets and **text** into bold. Triggers on "draft an email", "gmail draft", "reply to this thread by email", "update that draft", or /gmail-draft.
---

# gmail-draft

Create Gmail drafts that read like ones typed in Gmail's own compose window. The script `gmail-draft` lives next to this file; `install.sh` links it onto PATH, or link it by hand into `~/.local/bin`.

## Usage

```sh
gmail-draft --body FILE [--to ADDR] [--cc ADDR] [--bcc ADDR] [--from ALIAS] [--subject S] [--reply-to MESSAGE_ID] [--update DRAFT_ID] [--force]
```

- `--body FILE`: one paragraph per line, a blank line between paragraphs. Runs of `- ` or `1. ` lines become real Gmail lists; `**text**` becomes bold.
- `--from ALIAS`: a verified send-as alias for the From header (a reply in a thread sent from an alias needs it, or Gmail falls back to the primary address).
- `--reply-to MESSAGE_ID`: threads the draft under that message (In-Reply-To, References, threadId, "Re:" subject).
- `--update DRAFT_ID`: replaces that draft's text in place and keeps its id, thread and attachments. It refuses to run if Gmail saved the draft since this tool last wrote it, which means it was edited there or a compose window has it open. An open window does not show the change, and its next save puts the old text back: wait until it is closed, merge any hand edits into the body, then pass `--force`.
- With `--update`, leave out `--to`, `--cc`, `--bcc` and `--subject` unless one of them is what changes: the draft keeps its own. A refusal lists what the draft has now, so read it before `--force`. Copies stay unless `--cc` or `--bcc` is given, and an empty value (`--cc ""`) removes them. The draft as it was is kept in `~/.cache/gmail-draft/<draft id>.before-<time>.eml`; if the tool reports a mismatch after writing, that file has the original.
- Another Google account: set `GOOGLE_WORKSPACE_CLI_CONFIG_DIR` to that account's gws config directory before calling.

## Rules

- If a skill holds the user's own rules for messages (such as `message-drafting`), load it before writing or changing the text. This skill only covers how a draft is built and stored.
- Never hard-wrap prose. The tool unwraps lines inside a paragraph, adds the HTML part, and keeps the plain-text part on long lines, so the recipient never sees ragged breaks.
- Drafts only. Sending stays with the user; report the draft id and stop.
- When a draft is superseded, update it in place with `--update`; never delete and recreate it, and never leave two drafts in one thread.
- Read the draft back after a minute, not only at once: an open window can still overwrite it.
