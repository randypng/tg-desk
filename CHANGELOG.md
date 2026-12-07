# Changelog

## 0.1.0

Initial release.

- `tg-desk` (alias `tg`): a Telethon CLI for a Telegram user account. Commands: `login`, `me`, `dialogs`, `unread`, `read`, `send`, `reply`, `join`, `leave`, `search-chats`, `click`.
- Several accounts at once (`--account`), each with its own session, send log and pacing.
- Built-in send and join pacing, FloodWait and PeerFlood handling, and a per-account CSV log.
- Optional stdio MCP server (`tg-desk-mcp`) with the same operations and the same pacing.
