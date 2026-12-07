import asyncio
import csv

import pytest
from telethon import errors

from tg_desk import ops
from tg_desk.config import Limits
from tg_desk.pacing import Pacer


def pacer(tmp_path):
    t = [1_800_000_000.0]
    return Pacer("alice", tmp_path, Limits(min_gap=90), clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s)), t


def rows(p):
    return list(csv.DictReader(open(p.csv_path)))


def test_flood_wait_is_logged_slept_once_and_not_retried(tmp_path, monkeypatch):
    p, t = pacer(tmp_path)
    slept, calls = [], []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(ops.asyncio, "sleep", fake_sleep)

    async def go():
        calls.append(1)
        raise errors.FloodWaitError(request=None, capture=42)

    with pytest.raises(ops.OpError) as e:
        asyncio.run(ops.guarded(p, "send", "@room", "hi", go, log=lambda *_: None))
    assert e.value.code == 4 and len(calls) == 1 and slept == [43]
    assert rows(p)[0]["status"] == "flood_wait_42s"
    assert p.cooldown_remaining() > 0


def test_long_flood_wait_does_not_sleep(tmp_path, monkeypatch):
    p, t = pacer(tmp_path)
    monkeypatch.setattr(ops.asyncio, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("slept")))

    async def go():
        raise errors.FloodWaitError(request=None, capture=7200)

    with pytest.raises(ops.OpError):
        asyncio.run(ops.guarded(p, "send", "@room", "hi", go, log=lambda *_: None))
    assert p.check("send").blocked


def test_peer_flood_pauses_account(tmp_path):
    p, t = pacer(tmp_path)

    async def go():
        raise errors.PeerFloodError(request=None)

    with pytest.raises(ops.OpError) as e:
        asyncio.run(ops.guarded(p, "send", "@room", "hi", go, log=lambda *_: None))
    assert "PeerFlood" in str(e.value) and p.check("send").blocked


def test_success_logs_ok_and_second_send_waits_gap(tmp_path):
    p, t = pacer(tmp_path)

    async def go():
        return 77, {"msg_id": 77}

    assert asyncio.run(ops.guarded(p, "send", "@room", "hello", go, log=lambda *_: None)) == {"msg_id": 77}
    start = t[0]
    asyncio.run(ops.guarded(p, "reply", "@room", "again", go, log=lambda *_: None))
    assert t[0] - start >= 90  # slept the full gap via injected sleep
    assert [r["status"] for r in rows(p)] == ["ok", "ok"]


def test_cap_refusal_is_clean(tmp_path):
    p, t = pacer(tmp_path)
    p.limits = Limits(daily_cap=1, min_gap=0)
    p.record("send", "@r", 1, "ok", "x")

    async def go():
        raise AssertionError("must not be called")

    with pytest.raises(ops.OpError) as e:
        asyncio.run(ops.guarded(p, "send", "@r", "x", go, log=lambda *_: None))
    assert e.value.code == 5 and "daily cap" in str(e.value)


def test_mcp_server_imports_and_registers_tools():
    pytest.importorskip("mcp")
    from tg_desk import mcp_server
    names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert {"tg_send", "tg_read", "tg_join", "tg_me"} <= names
