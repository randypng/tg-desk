"""Event-driven listener: wake a webhook when Telegram activity needs a human (or an agent).

``tg-desk watch`` stays connected with an account's session and reports, in batches:

  dm       an incoming private message from a real user
  reply    a reply to one of our own messages in a group
  mention  an @mention of our username in a group

Channels, service messages, bots and Telegram's own service account (777000, which sends login
codes) are ignored. Events are batched for ``--batch-seconds`` after the first one, then one JSON
payload is POSTed to the hook URL with ``Authorization: Bearer <secret>``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

from telethon import errors, events

from .config import ConfigError, Paths, ensure_private_dir, harden_file
from .lock import WatcherLock
from .ops import OpError

TELEGRAM_SERVICE_ID = 777000
TEXT_LIMIT = 500
RETRY_DELAYS = (2.0, 6.0, 15.0)  # waits between the 4 attempts: first try + 3 retries


def hooks_dir(paths: Paths) -> Path:
    raw = os.environ.get("TG_DESK_HOOKS_DIR")
    return Path(raw).expanduser() if raw else paths.config_dir / "tg-hooks"


def default_hook_files(paths: Paths, account: str):
    d = hooks_dir(paths)
    return d / f"{account}.url", d / f"{account}.secret"


def read_hook_files(url_file: Path, secret_file: Path):
    try:
        url = Path(url_file).expanduser().read_text().strip()
        secret = Path(secret_file).expanduser().read_text().strip()
    except OSError:
        raise ConfigError(f"cannot read hook files ({url_file}, {secret_file}); both must exist")
    if not url.startswith(("http://", "https://")):
        raise ConfigError(f"{url_file} must contain an http(s) URL")
    if not secret:
        raise ConfigError(f"{secret_file} is empty")
    return url, secret


def stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# -- classification ---------------------------------------------------------------------
def _mentions(text: str, username: Optional[str]) -> bool:
    if not username or not text:
        return False
    return re.search(r"(?<![A-Za-z0-9_])@" + re.escape(username) + r"(?![A-Za-z0-9_])", text, re.I) is not None


def title_of(entity) -> str:
    """Display name for a user (first + last name) or a group (title). Duck-typed."""
    if hasattr(entity, "first_name"):
        return " ".join(p for p in (entity.first_name, getattr(entity, "last_name", None)) if p) \
            or (getattr(entity, "username", None) or str(entity.id))
    return getattr(entity, "title", None) or str(getattr(entity, "id", "?"))


def _is_person(sender) -> bool:
    return sender is not None and hasattr(sender, "first_name") and not getattr(sender, "bot", False) \
        and getattr(sender, "id", None) != TELEGRAM_SERVICE_ID


async def classify(event, my_username: Optional[str]) -> Optional[dict]:
    """Return an event dict for something worth waking up for, else None."""
    msg = event.message
    if getattr(event, "out", False) or getattr(msg, "out", False):
        return None
    if getattr(msg, "action", None) is not None:  # joins, pins, title changes ...
        return None
    if event.is_private:
        kind = "dm"
    elif event.is_group:
        kind = None
        if getattr(msg, "reply_to", None) is not None:
            try:
                replied = await event.get_reply_message()
            except Exception:
                replied = None
            if replied is not None and getattr(replied, "out", False):
                kind = "reply"
        if kind is None and (getattr(msg, "mentioned", False) or _mentions(msg.raw_text or "", my_username)):
            kind = "mention"
        if kind is None:
            return None
    else:  # broadcast channels
        return None
    sender = await event.get_sender()
    if not _is_person(sender):
        return None
    chat = await event.get_chat() if kind != "dm" else sender
    date = msg.date
    if date is not None and date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return {
        "kind": kind,
        "chat_id": getattr(event, "chat_id", None),
        "chat_title": title_of(chat) if chat is not None else None,
        "chat_username": getattr(chat, "username", None),
        "sender_name": title_of(sender),
        "sender_username": getattr(sender, "username", None),
        "msg_id": msg.id,
        "date_iso": date.isoformat() if date is not None else None,
        "text": (msg.raw_text or "")[:TEXT_LIMIT],
    }


# -- delivery ---------------------------------------------------------------------------
def post_json(url: str, secret: str, payload: dict, timeout: float = 20.0) -> int:
    """POST the payload; return the HTTP status (non-2xx statuses are returned, not raised)."""
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {secret}",
                 "User-Agent": "tg-desk-watch/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def deliver(url: str, secret: str, payload: dict, log: Callable[[str], None], post=post_json,
            sleep=time.sleep, delays=RETRY_DELAYS) -> int:
    """POST with up to 3 retries. Returns the final status (0 means no HTTP response). Blocking."""
    status = 0
    for attempt in range(len(delays) + 1):
        try:
            status = post(url, secret, payload)
        except Exception as e:  # network trouble; never include the URL (it is a credential)
            status = 0
            log(f"hook post attempt {attempt + 1} failed: {type(e).__name__}")
        else:
            if 200 <= status < 300:
                log(f"hook delivered {payload['count']} event(s), HTTP {status}")
                return status
            log(f"hook post attempt {attempt + 1} got HTTP {status}")
        if attempt < len(delays):
            sleep(delays[attempt])
    log(f"hook delivery FAILED after {len(delays) + 1} attempts; batch kept in the events log")
    return status


class Batcher:
    """Collects events; flushes one payload ``batch_seconds`` after the first event of a batch."""

    def __init__(self, account: str, batch_seconds: float, send: Callable[[dict], "asyncio.Future"]):
        self.account, self.batch_seconds, self.send = account, batch_seconds, send
        self._events: List[dict] = []
        self._task: Optional[asyncio.Task] = None
        self._sending = False

    def add(self, ev: dict) -> None:
        self._events.append(ev)
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._later())

    async def _later(self) -> None:
        await asyncio.sleep(self.batch_seconds)
        await self.flush()

    def payload(self) -> Optional[dict]:
        if not self._events:
            return None
        evs, self._events = self._events, []
        return {"account": self.account, "events": evs, "count": len(evs)}

    async def flush(self) -> None:
        p = self.payload()
        if p is not None:
            self._sending = True
            try:
                await self.send(p)
            finally:
                self._sending = False

    async def close(self) -> None:
        """Flush what is pending right now (used on shutdown)."""
        if self._task is not None and not self._task.done() and not self._sending \
                and self._task is not asyncio.current_task():
            self._task.cancel()
        await self.flush()


def append_log(log_dir: Path, account: str, payload: dict, delivery: str) -> None:
    ensure_private_dir(log_dir)
    path = log_dir / f"{account}-events.jsonl"
    line = {"logged_at": datetime.now(timezone.utc).isoformat(), "delivery": delivery, **payload}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")
    harden_file(path)


# -- the watcher ------------------------------------------------------------------------
async def watch(paths: Paths, account: str, url_file: Optional[Path] = None, secret_file: Optional[Path] = None,
                batch_seconds: float = 60.0, dry_run: bool = False,
                log: Callable[[str], None] = None, run_seconds: Optional[float] = None) -> int:
    from .session import make_client  # local import: session pulls in login helpers

    def say(msg: str) -> None:
        print(f"{stamp()} [{account}] {msg}", file=sys.stderr, flush=True)

    log = log or say
    url = secret = None
    if not dry_run:
        du, ds = default_hook_files(paths, account)
        url, secret = read_hook_files(url_file or du, secret_file or ds)

    async def send(payload: dict) -> None:
        if dry_run:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
            append_log(paths.log_dir, account, payload, "dry-run")
            return
        status = await asyncio.to_thread(deliver, url, secret, payload, log)
        append_log(paths.log_dir, account, payload, "ok" if 200 <= status < 300 else f"failed:{status}")

    stop = {"now": False}

    def running() -> bool:
        if stop["now"]:
            return False
        return run_seconds is None or time.monotonic() - started < run_seconds

    try:
        import signal
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: stop.__setitem__("now", True))
    except (NotImplementedError, RuntimeError, ValueError):
        pass

    batcher = Batcher(account, batch_seconds, send)
    lock = WatcherLock(paths, account)
    started = time.monotonic()
    backoff, attempts = 5.0, 0
    try:
        while running():
            await lock.acquire()
            if not running():
                lock.release()
                break
            client = make_client(paths, account, receive_updates=True)
            connected_at = None
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise OpError(f"account {account!r} is not logged in. Run: tg-desk login --account {account}", code=3)
                me = await client.get_me()
                username = me.username

                async def on_message(event, _u=username):
                    try:
                        ev = await classify(event, _u)
                    except Exception as e:
                        log(f"classify failed: {type(e).__name__}")
                        return
                    if ev:
                        log(f"event {ev['kind']} in chat {ev['chat_id']} (msg {ev['msg_id']})")
                        batcher.add(ev)

                client.add_event_handler(on_message, events.NewMessage(incoming=True))
                log(f"watching as @{username or me.id} (batch {batch_seconds:g}s{', dry-run' if dry_run else ''})")
                connected_at = time.monotonic()
                backoff, attempts = 5.0, 0
                disc = client.disconnected
                while running():
                    done, _ = await asyncio.wait({disc}, timeout=1.0)
                    if done:
                        log("connection lost; reconnecting")
                        break
                    if lock.should_yield():
                        log("another tg-desk command needs the session; stepping aside")
                        break
                else:
                    log("stopping")
            except (errors.AuthKeyError, errors.UnauthorizedError):
                raise OpError(f"session for {account!r} is no longer valid; log in again", code=3)
            except (ConnectionError, OSError, asyncio.TimeoutError) as e:
                attempts += 1
                log(f"cannot reach Telegram ({type(e).__name__}); retrying in {backoff:g}s")
                lock.release()
                try:
                    await client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300.0)
                continue
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                lock.release()
            # Stepping aside or reconnecting: wait for any command to finish before retaking the lock.
            if connected_at is not None and time.monotonic() - connected_at < 2.0:
                await asyncio.sleep(2.0)
        return 0
    finally:
        await batcher.close()
        lock.release()
