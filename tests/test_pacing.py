import csv

import pytest

from tg_desk.config import Limits
from tg_desk.pacing import Pacer, PacingError, clip


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def make(tmp_path, **kw):
    c = Clock()
    return Pacer("alice", tmp_path, Limits(**kw), clock=c.now, sleep=c.sleep), c


def test_first_send_is_ready(tmp_path):
    p, _ = make(tmp_path)
    d = p.check("send")
    assert d.wait == 0 and not d.blocked and d.count_24h == 0


def test_min_gap_enforced_and_slept(tmp_path):
    p, c = make(tmp_path)
    p.record("send", "@room", 1, "ok", "hi")
    c.t += 30
    assert 59 < p.check("send").wait <= 60
    with p.locked():
        p.wait_turn("send")
    assert c.slept and 59 < c.slept[0] <= 60
    assert p.check("send").wait == 0


def test_no_wait_raises(tmp_path):
    p, c = make(tmp_path)
    p.record("send", "@room", 1, "ok", "hi")
    with pytest.raises(PacingError):
        p.wait_turn("send", no_wait=True)


def test_reply_shares_send_bucket_but_join_does_not(tmp_path):
    p, c = make(tmp_path)
    p.record("reply", "@room", 1, "ok", "hi")
    assert p.check("send").wait > 0
    assert p.check("join").wait == 0


def test_daily_cap_blocks_and_ages_out(tmp_path):
    p, c = make(tmp_path, daily_cap=3, min_gap=10)
    for i in range(3):
        p.record("send", "@room", i, "ok", "x")
        c.t += 11
    d = p.check("send")
    assert d.blocked and d.count_24h == 3
    c.t += 24 * 3600
    assert not p.check("send").blocked


def test_failed_sends_do_not_count(tmp_path):
    p, c = make(tmp_path, daily_cap=1)
    p.record("send", "@room", None, "error_ChatWriteForbiddenError", "x")
    assert p.check("send").count_24h == 0


def test_cooldown_short_waits_long_blocks(tmp_path):
    p, c = make(tmp_path, max_flood_sleep=300)
    p.set_cooldown(100, "flood")
    assert 99 < p.check("send").wait <= 100
    p.set_cooldown(3600, "peer")
    assert p.check("send").blocked


def test_log_truncates_and_never_stores_long_bodies(tmp_path):
    p, _ = make(tmp_path)
    p.record("send", "@room", 5, "ok", "a" * 500 + "\nsecond line")
    row = list(csv.DictReader(open(p.csv_path)))[0]
    assert len(row["text"]) == 200 and "\n" not in row["text"]
    assert row["account"] == "alice" and row["status"] == "ok"
    assert oct(p.csv_path.stat().st_mode & 0o777) == "0o600"


def test_clip_short_text_untouched():
    assert clip("hello") == "hello"


def test_account_name_validation(tmp_path):
    from tg_desk.config import ConfigError
    with pytest.raises(ConfigError):
        Pacer("../evil", tmp_path, Limits())
