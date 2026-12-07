"""Configuration, paths and secrets handling.

Everything lives under one config directory (default ``~/.config/tg-desk``) and
every path can be overridden with an environment variable:

    TG_DESK_CONFIG_DIR    base directory                    (~/.config/tg-desk)
    TG_DESK_ENV_FILE      file holding TG_API_ID/TG_API_HASH ($CONFIG_DIR/telegram_api.env)
    TG_DESK_SESSIONS_DIR  Telethon session files            ($CONFIG_DIR/sessions)
    TG_DESK_LOG_DIR       send logs, locks, cooldown state  ($CONFIG_DIR/logs)
    TG_DESK_PROXY         optional proxy URL, e.g. socks5://127.0.0.1:1080 or
                          http://127.0.0.1:8080 (needed where raw TCP to Telegram is blocked)

API credentials can also be supplied directly through the TG_API_ID and
TG_API_HASH environment variables.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ConfigError(Exception):
    """A user-fixable configuration problem. Message is safe to print."""


def _path(env: str, default: Path) -> Path:
    raw = os.environ.get(env)
    return Path(raw).expanduser() if raw else default


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got a non-integer value")
    if value < 0:
        raise ConfigError(f"{name} must not be negative")
    return value


@dataclass(frozen=True)
class Paths:
    config_dir: Path
    env_file: Path
    sessions_dir: Path
    log_dir: Path

    @staticmethod
    def from_env() -> "Paths":
        config_dir = _path("TG_DESK_CONFIG_DIR", Path.home() / ".config" / "tg-desk")
        return Paths(
            config_dir=config_dir,
            env_file=_path("TG_DESK_ENV_FILE", config_dir / "telegram_api.env"),
            sessions_dir=_path("TG_DESK_SESSIONS_DIR", config_dir / "sessions"),
            log_dir=_path("TG_DESK_LOG_DIR", config_dir / "logs"),
        )


@dataclass(frozen=True)
class Limits:
    """Pacing limits. Defaults are deliberately conservative."""

    min_gap: int = 90          # seconds between two sends from one account
    daily_cap: int = 40        # sends per rolling 24h per account
    join_gap: int = 60         # seconds between two joins
    join_daily_cap: int = 20   # joins per rolling 24h
    max_flood_sleep: int = 300  # longest FloodWait we will sleep through

    @staticmethod
    def from_env(min_gap=None, daily_cap=None) -> "Limits":
        d = Limits()
        return Limits(
            min_gap=_int_env("TG_DESK_MIN_GAP", d.min_gap) if min_gap is None else min_gap,
            daily_cap=_int_env("TG_DESK_DAILY_CAP", d.daily_cap) if daily_cap is None else daily_cap,
            join_gap=_int_env("TG_DESK_JOIN_GAP", d.join_gap),
            join_daily_cap=_int_env("TG_DESK_JOIN_DAILY_CAP", d.join_daily_cap),
            max_flood_sleep=_int_env("TG_DESK_MAX_FLOOD_SLEEP", d.max_flood_sleep),
        )


def validate_account(name: str) -> str:
    if not name or not ACCOUNT_RE.match(name):
        raise ConfigError(
            "invalid account name: use letters, digits, '.', '_' or '-' (max 64 chars)"
        )
    return name


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def harden_file(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def session_path(paths: Paths, account: str) -> Path:
    """Path Telethon uses (it appends '.session')."""
    validate_account(account)
    ensure_private_dir(paths.config_dir)
    ensure_private_dir(paths.sessions_dir)
    return paths.sessions_dir / account


def parse_env_file(path: Path) -> dict:
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def load_api_credentials(paths: Paths):
    """Return (api_id:int, api_hash:str). Never prints the values."""
    api_id = os.environ.get("TG_API_ID")
    api_hash = os.environ.get("TG_API_HASH")
    if not (api_id and api_hash):
        if not paths.env_file.is_file():
            raise ConfigError(
                f"Telegram API credentials not found. Expected {paths.env_file} with "
                "TG_API_ID=... and TG_API_HASH=... (get them at https://my.telegram.org "
                "-> API development tools), or set TG_API_ID and TG_API_HASH in the "
                "environment. See README.md."
            )
        try:
            mode = paths.env_file.stat().st_mode
            if mode & 0o077:
                harden_file(paths.env_file)
        except OSError:
            pass
        data = parse_env_file(paths.env_file)
        api_id = api_id or data.get("TG_API_ID")
        api_hash = api_hash or data.get("TG_API_HASH")
    if not api_id or not api_hash:
        raise ConfigError(
            f"{paths.env_file} must define both TG_API_ID and TG_API_HASH (values not shown)."
        )
    try:
        api_id_int = int(api_id)
    except ValueError:
        raise ConfigError("TG_API_ID must be a number (the numeric app id from my.telegram.org).")
    return api_id_int, api_hash


def proxy_from_env():
    """Parse TG_DESK_PROXY (scheme://[user:pass@]host:port) into a Telethon proxy tuple, or None."""
    raw = os.environ.get("TG_DESK_PROXY", "").strip()
    if not raw:
        return None
    from urllib.parse import unquote, urlparse

    u = urlparse(raw)
    scheme = {"socks5": "socks5", "socks5h": "socks5", "socks4": "socks4", "http": "http", "https": "http"}.get(u.scheme)
    if not scheme or not u.hostname or not u.port:
        raise ConfigError("TG_DESK_PROXY must look like socks5://host:port or http://host:port")
    if u.username:
        return (scheme, u.hostname, u.port, True, unquote(u.username), unquote(u.password or ""))
    return (scheme, u.hostname, u.port)
