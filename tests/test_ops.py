import asyncio
import json
import csv

import pytest
from telethon import errors, functions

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


# -- add-contact ----------------------------------------------------------------
from telethon.tl.types import User, Chat


def _user(**kw):
    d = dict(id=5, is_self=False, bot=False, access_hash=1,
             first_name="Bob", last_name="Example", username="bobexample")
    d.update(kw)
    return User(**d)


class _FakeClient:
    def __init__(self, entity, me=None):
        self.entity = entity
        self.me = me or User(id=1, is_self=True, access_hash=2, first_name="Alice",
                             username="aliceexample")
        self.calls = []

    async def get_entity(self, ref):
        return self.entity

    async def get_me(self):
        return self.me

    async def __call__(self, req):
        self.calls.append(req)
        return object()


def test_add_contact_uses_profile_names_empty_phone_and_hides_phone():
    client = _FakeClient(_user(phone="+15555550100", contact=False))
    res = asyncio.run(ops.add_contact(client, "@bobexample"))
    assert res["added"] is True
    assert res["contact"]["first_name"] == "Bob"
    assert res["contact"]["last_name"] == "Example"
    assert res["contact"]["username"] == "bobexample"
    assert res["contact"]["already_contact"] is False
    assert "phone" not in res and "phone" not in res["contact"]
    assert "+1555" not in json.dumps(res)
    assert len(client.calls) == 1
    req = client.calls[0]
    assert isinstance(req, functions.contacts.AddContactRequest)
    assert req.phone == ""
    assert req.add_phone_privacy_exception is False
    assert req.first_name == "Bob" and req.last_name == "Example"
    assert req.id.id == 5


def test_add_contact_overrides_and_dry_run_does_not_call_api():
    client = _FakeClient(_user())
    res = asyncio.run(ops.add_contact(client, "@bobexample", first="Sam", last="G", dry_run=True))
    assert res["dry_run"] is True
    assert res["would_add"]["first_name"] == "Sam"
    assert res["would_add"]["last_name"] == "G"
    assert res["would_add"]["profile_name"] == "Bob Example"
    assert client.calls == []


def test_add_contact_rejects_bot_group_and_self():
    with pytest.raises(ops.OpError, match="bot"):
        asyncio.run(ops.add_contact(_FakeClient(_user(bot=True)), "@SomeBot"))
    with pytest.raises(ops.OpError, match="not a user"):
        asyncio.run(ops.add_contact(_FakeClient(Chat(id=9, title="Group", photo=None, participants_count=2,
                                                    date=None, version=1)), "@group"))
    self_u = _user(id=1, is_self=True, username="aliceexample")
    with pytest.raises(ops.OpError, match="own contacts"):
        asyncio.run(ops.add_contact(_FakeClient(self_u, me=self_u), "@aliceexample"))
