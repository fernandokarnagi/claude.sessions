---
title: Mailbox
tags: [feature, integration, m365]
updated: 2026-11-10
---

# Mailbox (per-session M365 mail)

Opened from the 📧 button on a session's detail page. Badge shows `active/total` (active = unread or important).

## Files
- `server/m365.py`: Graph client. Device-code sign-in, refresh token in macOS Keychain (`agentos-m365`). Config in `server/.m365.json` (`client_id`, `tenant_id`).
- `server/emails.py`: per-session store `server/.emails.json`, pull jobs, flags, keywords, attachments, Discuss export.
- `server/app.py`: `/api/sessions/{sid}/mail/...` endpoints.
- `server/static/app.js`: `Mailbox` object. `server/static/style.css`: `.mail-*`.
- `tests/test_mailbox.py`.

## Hard rules (user-set)
- **Agent must never send email.** Scope is `Mail.ReadWrite offline_access`, never `Mail.Send`, and `m365.py` has no `/send` call. Outlook writes, all via `_write`: `isRead`, the follow-up `flag`, and reply drafts (`createReply`/`createReplyAll` + body PATCH on the draft). Tests pin this.
- **Matching is keyword-only.** No AI at pull or rescan (the AI title matcher was removed on 2026-11-10 as inaccurate). Pull refuses with 400 when the session has no keywords.
- Unmatched mail is never stored. Bodies are fetched live and never stored.
- Summarize and Draft send body text only; attachments never go to the model.
- Every action that changes Outlook or the session asks for confirmation first.

## Pull and rescan
- Pull: mail since `last_pull` (first time: 14 days). Rescan: ignores `last_pull` once, looks back 14 days. Use after changing keywords.
- Source: `/me/messages` across all folders minus Sent, Drafts, Deleted, Junk, Outbox (Outlook rules file mail into subfolders).
- Keywords: `fnmatch`, case-insensitive, `*` and `?` wildcards, each wrapped in `*...*`. Managed in the 🔑 popup.
- Runs as a background job on the server loop; survives page refresh, not a server restart. UI polls every 3s.
- Already-kept mail is never re-added, so flags and summaries survive.
- Reset (/clear) moves the whole mailbox to the new session id (`emails.rekey`, called from `api_reset`).

## Flags
| UI | Local | Outlook |
|---|---|---|
| ✓ / ↩ read | `read` | `isRead` |
| ☆ / ⭐ important | `important` | `flag.flagStatus` flagged / notFlagged |
| ✓✓ all read | all unread | `isRead` per mail, 5 at a time |
| 💬 Discuss | `discussed`, `read` | `isRead` |

Outlook goes first; the local flag follows only if Outlook accepts. Default list shows unread, important or discussed; 👁 shows read.

## Discuss
1. Export `.eml` (`/$value`) and attachments to `<workspace>/_email/<Subject_With_Underscores>/` (reused if present).
2. Copy both to `~/App/emails_attachment/<date>_<subject>_<key>/` (no spaces). OneDrive workspaces sync late, so the model reads the `~/App` copies.
3. Auto-send a prompt to the session (`Detail.send()`); if a turn is running, leave it in the composer.
4. Mark Discussed and read.

## Draft reply (📝)
Popup with an instruction textarea and a Reply-all box (on by default). `POST /mail/{key}/draft` sends body text + instruction to `summarizer.draft_reply`, then `m365.create_reply_draft` saves it in Outlook Drafts, unsent, on top of the quoted thread. Sets local `drafted_at` (📝 in the list). Signature (`DRAFT_SIGNATURE` in app.py: dash, blue bold name, title) goes under the reply, above the quoted thread.

## Add to task
Saves attachments to `~/App/emails_attachment/...` and creates a task citing their paths (see [[modules/policy-state]]).

## UI
Icon-only buttons with instant tooltips. Header: ⟳ pull, ↺ rescan, ✓✓ all read, 🔑 keywords, 👁 show read, ⏏/🔐 sign out/in, ✕. Reader: ⛶ full view (Esc exits), ☆, ✓, 💬, 📝 draft, ➕, ✨ summarize (popup with ↻ re-summarize). List and reader split 50/50. To/Cc collapse to one line with show more / show less.

## Gotchas
- LAN squid proxy blocks `login.microsoftonline.com`; `_send` retries without the proxy. Connecting times out after 5 s, so a proxy left over from another network also falls back to direct.
- Don't restart the server while a pull runs ([[ops/run-and-restart]]).

> [!note] Draft flow (2026-11-18)
> 📝 closes the mailbox and sends the session a chat prompt. The session reads `body.txt` (body only) in the ~/App attachment folder, writes the reply in chat, saves `reply.txt`, then POSTs it to `/mail/{key}/draft-save`. That endpoint adds `DRAFT_SIGNATURE` and creates the UNSENT Outlook draft. Old `summarizer.draft_reply` removed.

> [!note] Discussed (2026-11-20)
> Discuss sets the 💬 flag only and leaves read/unread alone. Discussed no longer keeps a mail in the default list: marking it read hides it.
