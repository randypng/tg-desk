"""Client construction and the non-interactive-friendly login flow."""

from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from getpass import getpass
from pathlib import Path
from typing import Optional

from telethon import TelegramClient, errors

from .config import (
    ConfigError, Paths, ensure_private_dir, harden_file, load_api_credentials, proxy_from_env, session_path,
)
from .lock import account_lock
from .ops import OpError


def make_client(paths: Paths, account: str, receive_updates: bool = False) -> TelegramClient:
    api_id, api_hash = load_api_credentials(paths)  # raises ConfigError when missing
    sp = session_path(paths, account)
    # receive_updates=False: one-shot commands only make explicit requests, which is lighter and calmer
    # for Telegram. The watcher turns updates on and catches up on what it missed while disconnected.
    return TelegramClient(str(sp), api_id, api_hash, receive_updates=receive_updates,
                          catch_up=receive_updates, proxy=proxy_from_env())


def _harden_session(paths: Paths, account: str) -> None:
    for suffix in (".session", ".session-journal"):
        p = paths.sessions_dir / f"{account}{suffix}"
        if p.exists():
            harden_file(p)


@asynccontextmanager
async def connected(paths: Paths, account: str):
    """Yield an authorised client, or raise ConfigError/OpError with a clean message."""
    async with account_lock(paths, account):
        client = make_client(paths, account)
        await client.connect()
        try:
            _harden_session(paths, account)
            if not await client.is_user_authorized():
                raise OpError(
                    f"account {account!r} is not logged in. Run: tg-desk login --account {account}",
                    code=3,
                )
            yield client
        finally:
            await client.disconnect()
            _harden_session(paths, account)


# -- login ----------------------------------------------------------------------------
class Secrets:
    """Reads code/password from files, stdin or a hidden prompt. Never echoes them."""

    def __init__(self, code_file=None, code_stdin=False, password_file=None, password_stdin=False):
        self.code_file, self.code_stdin = code_file, code_stdin
        self.password_file, self.password_stdin = password_file, password_stdin

    @staticmethod
    def _from_file(path) -> str:
        try:
            return Path(path).expanduser().read_text().strip()
        except OSError:
            raise ConfigError(f"cannot read secret file {path}")

    def have_code(self) -> bool:
        return bool(self.code_file or self.code_stdin)

    def have_password(self) -> bool:
        return bool(self.password_file or self.password_stdin)

    def code(self, interactive: bool) -> Optional[str]:
        if self.code_file:
            return self._from_file(self.code_file).replace(" ", "").replace("-", "")
        if self.code_stdin:
            return sys.stdin.readline().strip().replace(" ", "").replace("-", "")
        if interactive:
            return getpass("Login code (hidden): ").strip().replace(" ", "").replace("-", "")
        return None

    def password(self, interactive: bool) -> Optional[str]:
        if self.password_file:
            return self._from_file(self.password_file)
        if self.password_stdin:
            return sys.stdin.readline().rstrip("\r\n")
        if interactive:
            return getpass("2FA password (hidden): ")
        return None


def _pending_path(paths: Paths, account: str) -> Path:
    return paths.sessions_dir / f"{account}.pending.json"


async def login(paths: Paths, account: str, phone: Optional[str], secrets: Secrets, log=print, restart: bool = False) -> dict:
    async with account_lock(paths, account):
        return await _login(paths, account, phone, secrets, log, restart)


async def _login(paths: Paths, account: str, phone: Optional[str], secrets: Secrets, log=print, restart: bool = False) -> dict:
    """Log in in one or two steps.

    Interactive terminal: prompts for the code (hidden) and, if needed, the 2FA password (hidden).
    Non-interactive (agents): run once to request the code, then run again with --code-file or
    --code-stdin (and --password-file / --password-stdin if the account has 2FA).
    """
    interactive = sys.stdin.isatty() and not (secrets.code_stdin or secrets.password_stdin)
    client = make_client(paths, account)
    await client.connect()
    pending = _pending_path(paths, account)
    if restart:
        pending.unlink(missing_ok=True)
    try:
        _harden_session(paths, account)
        if await client.is_user_authorized():
            u = await client.get_me()
            return {"status": "already_logged_in", "id": u.id, "username": u.username}

        state = {}
        if pending.exists():
            try:
                state = json.loads(pending.read_text())
            except (OSError, ValueError):
                state = {}

        # Password-only continuation (the code step already succeeded earlier).
        if secrets.have_password() and not secrets.have_code() and (not state or state.get("code_ok")):
            return await _finish_password(client, paths, account, secrets, interactive)

        if state.get("code_ok") and not secrets.have_code():
            if interactive:
                return await _finish_password(client, paths, account, secrets, interactive)
            raise OpError("the code step is done; finish with --password-file <file> (or --password-stdin), or start over with --restart", code=3)

        phone = phone or state.get("phone")

        if not secrets.have_code():
            if not phone:
                if interactive:
                    phone = input("Phone number (international format, e.g. +15551234567): ").strip()
                else:
                    raise ConfigError("phone number required: pass --phone, --phone-file or set TG_DESK_PHONE")
            try:
                sent = await client.send_code_request(phone)
            except errors.PhoneNumberInvalidError:
                raise OpError("Telegram says that phone number is invalid")
            except errors.FloodWaitError as e:
                raise OpError(f"Telegram asks to wait {e.seconds}s before requesting another code", code=4)
            ensure_private_dir(paths.sessions_dir)
            pending.write_text(json.dumps({"phone": phone, "hash": sent.phone_code_hash}))
            harden_file(pending)
            _harden_session(paths, account)
            if not interactive:
                return {
                    "status": "code_requested",
                    "next": f"Telegram sent a login code to the account (usually inside the Telegram app). "
                            f"Put it in a file and run: tg-desk login --account {account} --code-file <file> "
                            f"[--password-file <file> if the account has 2FA]",
                }
            state = {"phone": phone, "hash": sent.phone_code_hash}
            log("Code sent. Check the Telegram app (or SMS).")

        if not state.get("hash") or not phone:
            raise OpError("no pending login: run the login command without --code-file first to request a code")
        code = secrets.code(interactive)
        if not code:
            raise ConfigError("login code required (--code-file, --code-stdin, or run in a terminal)")
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=state["hash"])
        except errors.SessionPasswordNeededError:
            pending.write_text(json.dumps({"phone": phone, "hash": state["hash"], "code_ok": True}))
            harden_file(pending)
            return await _finish_password(client, paths, account, secrets, interactive, pending)
        except errors.PhoneCodeInvalidError:
            raise OpError("that login code was not accepted (wrong code). Request a new one by re-running login without a code.", code=3)
        except errors.PhoneCodeExpiredError:
            pending.unlink(missing_ok=True)
            raise OpError("that login code has expired. Re-run login to request a new one.", code=3)
        return await _done(client, paths, account, pending)
    finally:
        await client.disconnect()
        _harden_session(paths, account)


async def _finish_password(client, paths, account, secrets, interactive, pending=None) -> dict:
    pw = secrets.password(interactive)
    if not pw:
        raise OpError(
            "this account has a 2FA password. Re-run login with --password-file <file> "
            "(or --password-stdin) to finish; the code step is already done.",
            code=3,
        )
    try:
        await client.sign_in(password=pw)
    except errors.PasswordHashInvalidError:
        raise OpError("the 2FA password was not accepted", code=3)
    return await _done(client, paths, account, pending or _pending_path(paths, account))


async def _done(client, paths, account, pending: Path) -> dict:
    pending.unlink(missing_ok=True)
    u = await client.get_me()
    _harden_session(paths, account)
    return {"status": "logged_in", "id": u.id, "username": u.username}
