import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from tg_desk import lock as lockmod
from tg_desk import watch as w
from tg_desk.config import Paths


def user(id=1, first="Ann", last=None, username="ann", bot=False):
    return NS(id=id, first_name=first, last_name=last, username=username, bot=bot)


class Ev:
    def __init__(self, *, private=False, group=False, out=False, text="hi", sender=None, chat=None,
                 reply_to=None, replied=None, mentioned=False, action=None, msg_id=7, chat_id=-100):
        self.is_private, self.is_group, self.out = private, group, out
        self.chat_id = chat_id
        self.message = NS(id=msg_id, raw_text=text, out=out, reply_to=reply_to, mentioned=mentioned,
                          action=action, date=datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc))
        self._sender, self._chat, self._replied = sender, chat, replied

    async def get_sender(self): return self._sender
    async def get_chat(self): return self._chat
    async def get_reply_message(self): return self._replied


def cls(ev, me="alice"):
    return asyncio.run(w.classify(ev, me))


def test_dm_from_user():
    r = cls(Ev(private=True, sender=user(5, "Ann", "Lee", "annlee"), text="x" * 900, chat_id=5))
    assert r["kind"] == "dm" and r["sender_name"] == "Ann Lee" and r["sender_username"] == "annlee"
    assert r["chat_username"] == "annlee" and r["msg_id"] == 7 and len(r["text"]) == 500
    assert r["date_iso"] == "2026-12-07T12:00:00+00:00"
    assert set(r) == {"kind", "chat_id", "chat_title", "chat_username", "sender_name", "sender_username",
                      "msg_id", "date_iso", "text"}


def test_ignored_sources():
    assert cls(Ev(private=True, sender=user(bot=True))) is None            # bots
    assert cls(Ev(private=True, sender=user(id=777000))) is None           # Telegram login codes
    assert cls(Ev(private=True, sender=user(), out=True)) is None          # our own
    assert cls(Ev(private=True, sender=user(), action=object())) is None   # service message
    assert cls(Ev(sender=user(), chat=NS(title="News"))) is None           # broadcast channel
    assert cls(Ev(group=True, sender=NS(id=9, title="chan"), mentioned=True)) is None  # sender not a person
    assert cls(Ev(group=True, sender=user(), chat=NS(title="G", username=None), text="just chatting")) is None


def test_group_reply_and_mention():
    g = NS(title="Traders", username="traders")
    r = cls(Ev(group=True, sender=user(), chat=g, reply_to=NS(), replied=NS(out=True)))
    assert r["kind"] == "reply" and r["chat_title"] == "Traders" and r["chat_username"] == "traders"
    assert cls(Ev(group=True, sender=user(), chat=g, reply_to=NS(), replied=NS(out=False))) is None
    assert cls(Ev(group=True, sender=user(), chat=g, text="hey @Alice look", ))["kind"] == "mention"
    assert cls(Ev(group=True, sender=user(), chat=g, text="x", mentioned=True))["kind"] == "mention"
    assert cls(Ev(group=True, sender=user(), chat=g, text="@alice_other hi")) is None
    # reply to us that also mentions us is one event, kind reply
    assert cls(Ev(group=True, sender=user(), chat=g, text="@alice", reply_to=NS(), replied=NS(out=True)))["kind"] == "reply"


def test_batcher_batches_after_first_event_and_payload_shape():
    sent = []

    async def go():
        async def send(p): sent.append(p)
        b = w.Batcher("alice", 0.2, send)
        b.add({"kind": "dm", "n": 1})
        await asyncio.sleep(0.05)
        b.add({"kind": "reply", "n": 2})
        await asyncio.sleep(0.4)
        assert len(sent) == 1
        b.add({"kind": "mention", "n": 3})   # second batch
        await b.close()                        # flushes pending immediately
    asyncio.run(go())
    assert [p["count"] for p in sent] == [2, 1]
    assert sent[0] == {"account": "alice", "events": [{"kind": "dm", "n": 1}, {"kind": "reply", "n": 2}], "count": 2}


def test_deliver_retries_three_times_then_gives_up(monkeypatch):
    calls, sleeps, logs = [], [], []
    def post(url, secret, payload): calls.append(1); return 500
    st = w.deliver("https://h/x", "SECRETVALUE", {"count": 1}, logs.append, post=post, sleep=sleeps.append)
    assert st == 500 and len(calls) == 4 and len(sleeps) == 3
    assert not any("SECRETVALUE" in l or "https://h" in l for l in logs)


def test_deliver_stops_on_2xx_and_survives_network_errors():
    seq = iter([OSError("boom"), 502, 204])
    def post(*a):
        v = next(seq)
        if isinstance(v, Exception): raise v
        return v
    logs = []
    assert w.deliver("u", "s", {"count": 2}, logs.append, post=post, sleep=lambda s: None) == 204


def test_post_json_sends_bearer_header(monkeypatch):
    seen = {}
    class R:
        status = 202
        def __enter__(s): return s
        def __exit__(s, *a): return False
    def fake(req, timeout=0):
        seen["h"] = dict(req.header_items()); seen["body"] = req.data; seen["m"] = req.get_method()
        return R()
    monkeypatch.setattr(w.urllib.request, "urlopen", fake)
    assert w.post_json("https://h/x", "tok", {"account": "a", "events": [], "count": 0}) == 202
    assert seen["h"]["Authorization"] == "Bearer tok" and seen["m"] == "POST"
    assert seen["h"]["Content-type"] == "application/json"
    assert json.loads(seen["body"])["account"] == "a"


def test_default_hook_files_and_reading(tmp_path, monkeypatch):
    monkeypatch.delenv("TG_DESK_HOOKS_DIR", raising=False)
    paths = Paths(tmp_path, tmp_path / "e", tmp_path / "s", tmp_path / "l")
    u, s = w.default_hook_files(paths, "alice")
    assert u == tmp_path / "tg-hooks" / "alice.url" and s == tmp_path / "tg-hooks" / "alice.secret"
    u.parent.mkdir(); u.write_text("https://h/x\n"); s.write_text(" tok \n")
    assert w.read_hook_files(u, s) == ("https://h/x", "tok")
    s.unlink()
    with pytest.raises(w.ConfigError):
        w.read_hook_files(u, s)


def test_event_log_appended(tmp_path):
    w.append_log(tmp_path, "alice", {"account": "alice", "events": [], "count": 0}, "dry-run")
    w.append_log(tmp_path, "alice", {"account": "alice", "events": [], "count": 0}, "ok")
    lines = [json.loads(l) for l in (tmp_path / "alice-events.jsonl").read_text().splitlines()]
    assert [l["delivery"] for l in lines] == ["dry-run", "ok"]


# -- session sharing ----------------------------------------------------------------
def test_command_waits_for_watcher_which_steps_aside(tmp_path):
    paths = Paths(tmp_path, tmp_path / "e", tmp_path / "s", tmp_path / "l")
    order = []

    async def go():
        wl = lockmod.WatcherLock(paths, "alice")
        await wl.acquire()
        order.append("watcher has it")

        async def watcher():
            while not wl.should_yield():
                await asyncio.sleep(0.05)
            wl.release(); order.append("watcher yielded")
            await wl.acquire(poll=0.05); order.append("watcher back")
            wl.release()

        async def command():
            async with lockmod.account_lock(paths, "alice", timeout=5, poll=0.05):
                order.append("command running")
                await asyncio.sleep(0.2)

        await asyncio.gather(watcher(), command())
    asyncio.run(go())
    assert order == ["watcher has it", "watcher yielded", "command running", "watcher back"]
    assert lockmod.pending_requests(paths, "alice") == 0


def test_busy_lock_times_out_cleanly(tmp_path):
    paths = Paths(tmp_path, tmp_path / "e", tmp_path / "s", tmp_path / "l")

    async def go():
        async with lockmod.account_lock(paths, "x"):
            from tg_desk.ops import OpError
            with pytest.raises(OpError):
                async with lockmod.account_lock(paths, "x", timeout=0.3, poll=0.05):
                    pass
    asyncio.run(go())
    assert lockmod.pending_requests(paths, "x") == 0
