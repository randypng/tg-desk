"""Command line interface: ``tg-desk`` (alias ``tg``)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from telethon import errors

from . import __version__, ops
from .config import ConfigError, Limits, Paths, validate_account
from .ops import OpError
from .pacing import Pacer
from .session import Secrets, connected, login
from . import watch as watchmod


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--account", default=os.environ.get("TG_DESK_ACCOUNT"),
                        help="account name (names its session file); or set TG_DESK_ACCOUNT")
    common.add_argument("--json", action="store_true", help="machine-readable output")

    pace = argparse.ArgumentParser(add_help=False)
    pace.add_argument("--dry-run", action="store_true",
                      help="check pacing and show what would happen; no network, nothing logged")
    pace.add_argument("--min-gap", type=int, default=None, help="min seconds between sends (default 90, env TG_DESK_MIN_GAP)")
    pace.add_argument("--daily-cap", type=int, default=None, help="max sends per rolling 24h (default 40, env TG_DESK_DAILY_CAP)")
    pace.add_argument("--no-wait", action="store_true", help="fail instead of sleeping when pacing says wait")

    p = argparse.ArgumentParser(prog="tg-desk", description="Telegram user-account CLI with built-in pacing.")
    p.add_argument("--version", action="version", version=f"tg-desk {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    s = sub.add_parser("watch", parents=[common], help="stay connected and POST a webhook when a DM, reply or @mention arrives")
    s.add_argument("--hook-url-file", help="file holding the webhook URL (default <config>/tg-hooks/<account>.url)")
    s.add_argument("--hook-secret-file", help="file holding the bearer secret (default <config>/tg-hooks/<account>.secret)")
    s.add_argument("--batch-seconds", type=float, default=60.0,
                   help="collect events this long after the first one, then send one payload (default 60)")
    s.add_argument("--dry-run", action="store_true", help="print payloads instead of POSTing (hook files not needed)")

    s = sub.add_parser("login", parents=[common], help="log an account in (phone, code, optional 2FA password)")
    s.add_argument("--phone", help="phone in international format (or env TG_DESK_PHONE)")
    s.add_argument("--phone-file", help="read the phone number from a file")
    s.add_argument("--code-file", help="file containing the login code (deleted by you afterwards)")
    s.add_argument("--code-stdin", action="store_true", help="read the login code from the first stdin line")
    s.add_argument("--password-file", help="file containing the 2FA password")
    s.add_argument("--password-stdin", action="store_true", help="read the 2FA password from stdin")
    s.add_argument("--restart", action="store_true", help="discard a half-finished login and start over")

    sub.add_parser("me", parents=[common], help="show the logged-in account")

    s = sub.add_parser("dialogs", parents=[common], help="list recent chats")
    s.add_argument("--limit", type=int, default=30)

    s = sub.add_parser("unread", parents=[common], help="list chats with unread messages (does not mark them read)")
    s.add_argument("--limit", type=int, default=100, help="how many recent dialogs to scan")

    s = sub.add_parser("read", parents=[common], help="read recent messages of a chat")
    s.add_argument("chat", help="@username, t.me link, numeric id, 'me', or part of a chat title")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--mark-read", action="store_true", help="also mark the chat as read")

    s = sub.add_parser("send", parents=[common, pace], help="send a message")
    s.add_argument("chat")
    s.add_argument("text", nargs="?", help="message text (or use --file / '-' for stdin)")
    s.add_argument("--file", help="read the message text from a file")
    s.add_argument("--no-preview", action="store_true", help="disable link preview")

    s = sub.add_parser("reply", parents=[common, pace], help="reply to a message by id")
    s.add_argument("chat")
    s.add_argument("msg_id", type=int)
    s.add_argument("text", nargs="?")
    s.add_argument("--file")
    s.add_argument("--no-preview", action="store_true")

    s = sub.add_parser("join", parents=[common, pace], help="join a group/channel by invite link or @username")
    s.add_argument("target")

    s = sub.add_parser("leave", parents=[common], help="leave a group/channel")
    s.add_argument("chat")

    s = sub.add_parser("search-chats", parents=[common], help="search your dialogs and Telegram's public directory")
    s.add_argument("query")
    s.add_argument("--local", action="store_true", help="only search your own dialogs")

    s = sub.add_parser("click", parents=[common], help="press an inline button, e.g. a join captcha")
    s.add_argument("chat")
    s.add_argument("msg_id", type=int)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", help="exact button label")
    g.add_argument("--index", type=int, help="button position, 0-based")

    s = sub.add_parser("add-contact", parents=[common],
                       help="add a user as a contact by @username (no phone number is sent)")
    s.add_argument("user", help="@username, t.me link or user id")
    s.add_argument("--first", help="first name to store (default: the profile first name)")
    s.add_argument("--last", help="last name to store (default: the profile last name)")
    s.add_argument("--dry-run", action="store_true",
                   help="resolve and print the display name; do not add")

    return p


def _message_text(args) -> str:
    if args.file:
        try:
            return Path(args.file).expanduser().read_text().rstrip("\n")
        except OSError:
            raise ConfigError(f"cannot read {args.file}")
    if args.text == "-":
        return sys.stdin.read().rstrip("\n")
    if args.text is None:
        raise ConfigError("message text required (argument, --file, or '-' for stdin)")
    return args.text


def _out(args, data):
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return True
    return False


def _table(rows, cols):
    for r in rows:
        print("  ".join(str(r.get(c, "") if r.get(c) is not None else "") for c in cols))


def _pacer(args, paths) -> Pacer:
    return Pacer(args.account, paths.log_dir, Limits.from_env(args.min_gap, args.daily_cap))


async def run(args, paths: Paths) -> int:
    cmd = args.cmd
    if cmd == "login":
        phone = args.phone or os.environ.get("TG_DESK_PHONE")
        if args.phone_file:
            try:
                phone = Path(args.phone_file).expanduser().read_text().strip()
            except OSError:
                raise ConfigError(f"cannot read {args.phone_file}")
        res = await login(paths, args.account, phone,
                          Secrets(args.code_file, args.code_stdin, args.password_file, args.password_stdin),
                          log=eprint, restart=args.restart)
        if not _out(args, res):
            who = f" as @{res['username']}" if res.get("username") else ""
            if res["status"] == "code_requested":
                print(res["next"])
            else:
                print(f"{res['status'].replace('_', ' ')}{who} (id {res.get('id')})")
        return 0

    if cmd == "watch":
        if args.batch_seconds < 0:
            raise ConfigError("--batch-seconds must not be negative")
        return await watchmod.watch(paths, args.account, args.hook_url_file, args.hook_secret_file,
                                    args.batch_seconds, args.dry_run)

    # Dry-run: pacing check only, no network, no credentials needed.
    if getattr(args, "dry_run", False) and cmd in ("send", "reply", "join"):
        pacer = _pacer(args, paths)
        d = pacer.check(cmd)
        text = "" if cmd == "join" else _message_text(args)
        if cmd != "join" and len(text) > ops.MAX_MESSAGE:
            raise OpError(f"message is {len(text)} characters; Telegram's limit is {ops.MAX_MESSAGE}")
        info = {"dry_run": True, "action": cmd, "account": args.account, "ready": not d.blocked and d.wait <= 0,
                "wait_seconds": round(d.wait, 1), "blocked": d.blocked, "sent_24h": d.count_24h,
                "cap": d.cap, "min_gap": d.gap, "text_chars": len(text)}
        if not _out(args, info):
            print(f"DRY RUN {cmd} as {args.account}: {d.describe()}")
        return 0 if not d.blocked else 5

    async with connected(paths, args.account) as client:
        if cmd == "me":
            res = await ops.me(client)
            if not _out(args, res):
                print(f"id {res['id']}  @{res['username'] or '-'}  {res['name']}  premium={res['premium']}  restricted={res['restricted']}  phone=(hidden)")
        elif cmd in ("dialogs", "unread"):
            rows = await (ops.dialogs(client, args.limit) if cmd == "dialogs" else ops.unread(client, args.limit))
            if not _out(args, rows):
                if not rows:
                    print("(none)")
                for r in rows:
                    un = f"[{r['unread']} unread]" if r["unread"] else ""
                    print(f"{r['id']}\t{r['type']}\t{r['title']}\t@{r['username'] or '-'}\t{un}\t{r['last']}")
        elif cmd == "read":
            rows = await ops.read(client, args.chat, args.limit, args.mark_read)
            if not _out(args, rows):
                for r in rows:
                    rt = f" (reply to {r['reply_to']})" if r["reply_to"] else ""
                    btn = f"  [buttons: {', '.join(r['buttons'])}]" if r["buttons"] else ""
                    print(f"#{r['id']} {r['date']} {r['from']}{rt}: {r['text']}{btn}")
        elif cmd in ("send", "reply"):
            text = _message_text(args)
            res = await ops.send(client, _pacer(args, paths), args.chat, text,
                                 reply_to=getattr(args, "msg_id", None), preview=not args.no_preview,
                                 log=eprint, no_wait=args.no_wait)
            if not _out(args, res):
                print(f"sent (message id {res['msg_id']}) to {res['chat']['title']}")
        elif cmd == "join":
            res = await ops.join(client, _pacer(args, paths), args.target, log=eprint, no_wait=args.no_wait)
            if not _out(args, res):
                print(res.get("note") or f"joined {res.get('chat', {}).get('title', '')}".strip())
        elif cmd == "leave":
            res = await ops.leave(client, Pacer(args.account, paths.log_dir, Limits.from_env()), args.chat)
            if not _out(args, res):
                print(f"left {res['left']['title']}")
        elif cmd == "search-chats":
            rows = await ops.search_chats(client, args.query, args.local)
            if not _out(args, rows):
                if not rows:
                    print("(no matches)")
                for r in rows:
                    print(f"{r['id']}\t{r['type']}\t{r['title']}\t@{r['username'] or '-'}\t{r['source']}")
        elif cmd == "click":
            res = await ops.click(client, args.chat, args.msg_id, args.text, args.index)
            if not _out(args, res):
                print(f"clicked {res['clicked']!r}" + (f"; bot answered: {res['answer']}" if res.get("answer") else ""))
        elif cmd == "add-contact":
            res = await ops.add_contact(client, args.user, args.first, args.last, dry_run=args.dry_run)
            if not _out(args, res):
                who = res.get("contact") or res.get("would_add") or {}
                un = f"@{who['username']}" if who.get("username") else (who.get("profile_name") or args.user)
                name = " ".join(p for p in (who.get("first_name"), who.get("last_name")) if p)
                label = un + (f" ({name})" if name else "")
                print(("would add " if res.get("dry_run") else "added ") + f"{label} as a contact")
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not args.account:
            raise ConfigError("--account <name> is required (or set TG_DESK_ACCOUNT)")
        validate_account(args.account)
        return asyncio.run(run(args, Paths.from_env()))
    except ConfigError as e:
        eprint(f"error: {e}")
        return 2
    except OpError as e:
        eprint(f"error: {e}")
        return e.code
    except errors.ApiIdInvalidError:
        eprint("error: Telegram rejected the api_id/api_hash combination. Re-check TG_API_ID and TG_API_HASH.")
        return 2
    except errors.RPCError as e:
        eprint(f"error: Telegram returned {type(e).__name__}: {e}")
        return 1
    except (ConnectionError, OSError, asyncio.TimeoutError) as e:
        eprint(f"error: could not reach Telegram ({type(e).__name__}). If raw TCP to Telegram is blocked "
               "on this network, set TG_DESK_PROXY (see README).")
        return 6
    except KeyboardInterrupt:
        eprint("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
