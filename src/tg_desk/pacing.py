"""Send pacing: minimum gap, daily cap, cooldowns, and the send log.

State is derived from the per-account CSV log, so it survives restarts and is
shared by every process using the same log directory. A per-account file lock
serialises concurrent senders so two agents cannot both slip under the gap.
"""

from __future__ import annotations

import csv
import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Limits, ensure_private_dir, harden_file, validate_account

LOG_FIELDS = ["timestamp_utc", "epoch", "account", "action", "chat", "msg_id", "status", "text"]
MAX_LOGGED_TEXT = 200
DAY = 24 * 3600

# Which actions share a pacing bucket.
KIND_OF = {"send": "send", "reply": "send", "join": "join"}


def clip(text: str, limit: int = MAX_LOGGED_TEXT) -> str:
    text = (text or "").replace("\r", " ").replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


class PacingError(Exception):
    """Pacing refuses the action. Message is safe to print."""


@dataclass
class Decision:
    kind: str
    wait: float          # seconds to wait before the action is allowed (0 = go now)
    count_24h: int
    cap: int
    gap: int
    blocked: str = ""    # non-empty: refused outright (cap reached / long cooldown)

    def describe(self) -> str:
        parts = [f"{self.kind}s in last 24h: {self.count_24h}/{self.cap}", f"min gap: {self.gap}s"]
        if self.blocked:
            parts.append("BLOCKED: " + self.blocked)
        elif self.wait > 0:
            parts.append(f"would wait {int(self.wait + 0.999)}s first")
        else:
            parts.append("ready now")
        return "; ".join(parts)


class Pacer:
    def __init__(self, account: str, log_dir: Path, limits: Limits, clock=time.time, sleep=time.sleep):
        self.account = validate_account(account)
        self.log_dir = Path(log_dir)
        self.limits = limits
        self.clock = clock
        self.sleep = sleep

    # -- files -------------------------------------------------------------
    @property
    def csv_path(self) -> Path:
        return self.log_dir / f"{self.account}-sends.csv"

    @property
    def lock_path(self) -> Path:
        return self.log_dir / f"{self.account}.lock"

    @property
    def cooldown_path(self) -> Path:
        return self.log_dir / f"{self.account}-cooldown.json"

    def _rows(self):
        if not self.csv_path.is_file():
            return []
        with self.csv_path.open(newline="") as fh:
            return list(csv.DictReader(fh))

    # -- state -------------------------------------------------------------
    def cooldown_remaining(self) -> float:
        try:
            until = float(json.loads(self.cooldown_path.read_text()).get("until", 0))
        except (OSError, ValueError):
            return 0.0
        return max(0.0, until - self.clock())

    def set_cooldown(self, seconds: float, reason: str) -> None:
        ensure_private_dir(self.log_dir)
        self.cooldown_path.write_text(
            json.dumps({"until": self.clock() + seconds, "reason": reason})
        )
        harden_file(self.cooldown_path)

    def check(self, action: str) -> Decision:
        kind = KIND_OF.get(action, action)
        if kind == "join":
            gap, cap = self.limits.join_gap, self.limits.join_daily_cap
        else:
            gap, cap = self.limits.min_gap, self.limits.daily_cap
        now = self.clock()
        times = [
            float(r["epoch"])
            for r in self._rows()
            if KIND_OF.get(r.get("action", ""), r.get("action")) == kind
            and r.get("status") == "ok"
            and r.get("epoch")
        ]
        recent = [t for t in times if now - t < DAY]
        wait = 0.0
        if recent:
            wait = max(0.0, max(recent) + gap - now)
        blocked = ""
        if len(recent) >= cap:
            frees = min(recent) + DAY - now
            blocked = f"daily cap of {cap} reached; the oldest one ages out in {int(frees)}s"
        cool = self.cooldown_remaining()
        if cool > 0:
            if cool > self.limits.max_flood_sleep:
                blocked = blocked or f"account cooldown active for another {int(cool)}s (Telegram limited it)"
            else:
                wait = max(wait, cool)
        return Decision(kind, wait, len(recent), cap, gap, blocked)

    # -- locking & logging ---------------------------------------------------
    @contextmanager
    def locked(self):
        ensure_private_dir(self.log_dir)
        fh = open(self.lock_path, "a")
        harden_file(self.lock_path)
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh, fcntl.LOCK_UN)
            finally:
                fh.close()

    def wait_turn(self, action: str, no_wait: bool = False, log=None) -> Decision:
        """Block until allowed (call while holding ``locked()``). Raises PacingError if refused."""
        d = self.check(action)
        if d.blocked:
            raise PacingError(d.blocked)
        if d.wait > 0:
            if no_wait:
                raise PacingError(f"too soon: wait {int(d.wait + 0.999)}s more (--no-wait given)")
            if log:
                log(f"pacing: sleeping {int(d.wait + 0.999)}s ({d.describe()})")
            self.sleep(d.wait)
        return d

    def record(self, action: str, chat: str, msg_id, status: str, text: str = "") -> None:
        ensure_private_dir(self.log_dir)
        new = not self.csv_path.is_file()
        now = self.clock()
        with self.csv_path.open("a", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(LOG_FIELDS)
            w.writerow([
                datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                f"{now:.0f}",
                self.account,
                action,
                clip(str(chat), 120),
                "" if msg_id is None else msg_id,
                status,
                clip(text),
            ])
        harden_file(self.csv_path)
