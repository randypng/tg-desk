# Changelog

## 0.2.0 — 2026-12-07

- `watch`: an event-driven listener that stays connected and POSTs a webhook when a private message arrives from a real user, someone replies to you in a group, or someone @mentions you in a group. Events are batched, failed deliveries are retried, and every batch is appended to `<log dir>/<account>-events.jsonl`.
- Session lock: a Telethon session file must not be used by two processes at once. Every command, the MCP server and `watch` take an exclusive file lock. A long-running watcher steps aside when another command needs the account, then reconnects and catches up.
- `add-contact` (and the MCP tool `tg_add_contact`): add a user as a contact by @username. No phone number is sent or printed (`phone=""`, `add_phone_privacy_exception=False`). Names default to the profile; `--first` / `--last` override them. `--dry-run` resolves and prints the display name without adding. This is not a message, so it is not paced and is not counted as a send.

## 0.1.0 — 2026-12-07

- First release: CLI and optional MCP server, multi-account sessions, built-in send pacing.
