"""Telegram operations shared by the CLI and the MCP server.

Every function takes a connected Telethon client and returns plain data.
Sends and joins go through ``guarded`` which applies pacing, FloodWait handling
and CSV logging.
"""

from __future__ import annotations

import asyncio
import re
from typing import Optional

from telethon import errors, functions, types, utils

from .pacing import Pacer, PacingError, clip

MAX_MESSAGE = 4096


class OpError(Exception):
    """Operation failed in a way the user should see. Message is safe to print."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


# -- entity helpers -------------------------------------------------------------
def kind_of(entity) -> str:
    if isinstance(entity, types.User):
        return "bot" if entity.bot else "user"
    if isinstance(entity, types.Chat):
        return "group"
    if isinstance(entity, types.Channel):
        return "group" if entity.megagroup else "channel"
    return "unknown"


def title_of(entity) -> str:
    if isinstance(entity, types.User):
        return " ".join(p for p in (entity.first_name, entity.last_name) if p) or (entity.username or str(entity.id))
    return getattr(entity, "title", None) or str(getattr(entity, "id", "?"))


def describe_entity(entity) -> dict:
    return {
        "id": utils.get_peer_id(entity),
        "type": kind_of(entity),
        "title": title_of(entity),
        "username": getattr(entity, "username", None),
    }


async def resolve_chat(client, ref: str):
    """Resolve @username, t.me link, numeric id, 'me', or a dialog title."""
    ref = ref.strip()
    if not ref:
        raise OpError("empty chat reference")
    if ref.lower() == "me":
        return await client.get_me()
    if re.fullmatch(r"-?\d+", ref):
        try:
            return await client.get_entity(int(ref))
        except (ValueError, errors.RPCError):
            async for d in client.iter_dialogs():
                if d.id == int(ref):
                    return d.entity
            raise OpError(f"no chat with id {ref} among this account's dialogs")
    if ref.startswith("@") or "t.me/" in ref or ref.startswith("tg://"):
        username, is_invite = utils.parse_username(ref)
        if is_invite:
            raise OpError("that is an invite link; use the 'join' command with it first")
        try:
            return await client.get_entity(username or ref)
        except (ValueError, errors.RPCError) as e:
            raise OpError(f"could not resolve {ref!r}: {type(e).__name__}")
    # dialog title: exact (case-insensitive) first, then unique substring
    needle = ref.lower()
    exact, partial = [], []
    async for d in client.iter_dialogs():
        name = (d.name or "").lower()
        if name == needle:
            exact.append(d.entity)
        elif needle in name:
            partial.append(d.entity)
    hits = exact or partial
    if len(hits) == 1:
        return hits[0]
    if not hits:
        try:
            return await client.get_entity(ref)  # bare username without '@'
        except (ValueError, errors.RPCError):
            raise OpError(f"no chat matches {ref!r}")
    names = ", ".join(repr(title_of(h)) for h in hits[:6])
    raise OpError(f"{ref!r} is ambiguous ({len(hits)} matches: {names}); use @username or numeric id")


# -- read-only operations -----------------------------------------------------------
async def me(client) -> dict:
    u = await client.get_me()
    return {
        "id": u.id,
        "username": u.username,
        "name": title_of(u),
        "premium": bool(getattr(u, "premium", False)),
        "restricted": bool(getattr(u, "restricted", False)),
        "phone": "(hidden)",
    }


def _preview(msg) -> str:
    if msg is None:
        return ""
    return clip(msg.message or (f"[{type(msg.media).__name__}]" if msg.media else ""), 80)


async def dialogs(client, limit: int = 30) -> list:
    out = []
    async for d in client.iter_dialogs(limit=limit):
        out.append({
            **describe_entity(d.entity),
            "unread": d.unread_count,
            "mentions": d.unread_mentions_count,
            "last": _preview(d.message),
        })
    return out


async def unread(client, limit: int = 100) -> list:
    return [d for d in await dialogs(client, limit) if d["unread"] or d["mentions"]]


async def read(client, chat: str, limit: int = 20, mark_read: bool = False) -> list:
    entity = await resolve_chat(client, chat)
    out = []
    async for m in client.iter_messages(entity, limit=limit):
        sender = getattr(m, "sender", None)
        out.append({
            "id": m.id,
            "date": m.date.strftime("%Y-%m-%d %H:%M:%SZ") if m.date else "",
            "from": "me" if m.out else (title_of(sender) if sender else str(m.sender_id or "")),
            "reply_to": m.reply_to_msg_id,
            "text": m.message or (f"[{type(m.media).__name__}]" if m.media else ""),
            "buttons": [b.text for row in (m.buttons or []) for b in row],
        })
    if mark_read:
        await client.send_read_acknowledge(entity)
    out.reverse()  # oldest first
    return out


async def search_chats(client, query: str, local_only: bool = False, limit: int = 15) -> list:
    results, seen = [], set()
    q = query.lower()
    async for d in client.iter_dialogs():
        if q in (d.name or "").lower() or q in (getattr(d.entity, "username", None) or "").lower():
            info = describe_entity(d.entity)
            info["source"] = "dialogs"
            results.append(info)
            seen.add(info["id"])
    if not local_only:
        found = await client(functions.contacts.SearchRequest(q=query, limit=limit))
        for ent in list(found.chats) + list(found.users):
            info = describe_entity(ent)
            if info["id"] in seen:
                continue
            info["source"] = "public search"
            results.append(info)
    return results


async def click(client, chat: str, msg_id: int, text: Optional[str] = None, index: Optional[int] = None) -> dict:
    """Press an inline button (e.g. a join-captcha 'I am human')."""
    entity = await resolve_chat(client, chat)
    msg = await client.get_messages(entity, ids=msg_id)
    if msg is None or not msg.buttons:
        raise OpError("that message has no buttons")
    labels = [b.text for row in msg.buttons for b in row]
    try:
        if text is not None:
            if text not in labels:
                raise OpError("no button with that text; available: " + ", ".join(repr(x) for x in labels))
            res = await msg.click(text=text)
        else:
            res = await msg.click(i=index or 0)
    except IndexError:
        raise OpError("button index out of range; available: " + ", ".join(repr(x) for x in labels))
    answer = getattr(res, "message", None)
    return {"clicked": text if text is not None else labels[index or 0], "answer": answer}


# -- guarded (paced + logged) operations ------------------------------------------------
async def guarded(pacer: Pacer, action: str, chat: str, text: str, coro_factory, log=print, no_wait=False):
    """Run a paced action. coro_factory() performs the Telegram call and returns (msg_id, result)."""
    with pacer.locked():
        try:
            pacer.wait_turn(action, no_wait=no_wait, log=log)
        except PacingError as e:
            raise OpError(str(e), code=5)
        try:
            msg_id, result = await coro_factory()
        except errors.FloodWaitError as e:  # includes SlowModeWaitError
            secs = int(e.seconds)
            pacer.record(action, chat, None, f"flood_wait_{secs}s", text)
            pacer.set_cooldown(secs + 5, f"FloodWait {secs}s")
            if secs <= pacer.limits.max_flood_sleep:
                log(f"FloodWait {secs}s from Telegram: sleeping, NOT retrying this {action}.")
                await asyncio.sleep(secs + 1)
            else:
                log(f"FloodWait {secs}s from Telegram: too long to wait here; cooldown recorded.")
            raise OpError(f"Telegram asked us to wait {secs}s (FloodWait). The {action} was not retried.", code=4)
        except errors.PeerFloodError:
            pacer.record(action, chat, None, "peer_flood", text)
            pacer.set_cooldown(6 * 3600, "PeerFlood")
            raise OpError(
                "Telegram refused with PeerFlood: this account is being limited for spam-like "
                "behaviour. Stopped, and paused this account's sends for 6h. Check @SpamBot.",
                code=4,
            )
        except (errors.RPCError, ValueError) as e:
            pacer.record(action, chat, None, f"error_{type(e).__name__}", text)
            raise OpError(f"Telegram rejected the {action}: {type(e).__name__}: {e}")
        pacer.record(action, chat, msg_id, "ok", text)
        return result


async def send(client, pacer, chat: str, text: str, reply_to: Optional[int] = None, preview: bool = True, log=print, no_wait=False) -> dict:
    if not text or not text.strip():
        raise OpError("message text is empty")
    if len(text) > MAX_MESSAGE:
        raise OpError(f"message is {len(text)} characters; Telegram's limit is {MAX_MESSAGE}")
    entity = await resolve_chat(client, chat)

    async def go():
        m = await client.send_message(entity, text, reply_to=reply_to, link_preview=preview)
        return m.id, {"chat": describe_entity(entity), "msg_id": m.id, "replied_to": reply_to}

    return await guarded(pacer, "reply" if reply_to else "send", chat, text, go, log=log, no_wait=no_wait)


async def join(client, pacer, target: str, log=print, no_wait=False) -> dict:
    username, is_invite = utils.parse_username(target)
    if not username:
        raise OpError("give an invite link (https://t.me/+...) or a public @username / t.me link")

    async def go():
        try:
            if is_invite:
                upd = await client(functions.messages.ImportChatInviteRequest(username))
                chats = getattr(upd, "chats", [])
                info = describe_entity(chats[0]) if chats else {}
                return None, {"joined": True, "chat": info}
            entity = await client.get_entity(username)
            if isinstance(entity, types.User):
                raise OpError("that is a user or bot, not a group or channel")
            await client(functions.channels.JoinChannelRequest(entity))
            return None, {"joined": True, "chat": describe_entity(entity)}
        except errors.UserAlreadyParticipantError:
            return None, {"joined": True, "note": "already a member"}
        except errors.InviteRequestSentError:
            return None, {"joined": False, "note": "join request sent; waiting for an admin to approve"}
        except (errors.InviteHashExpiredError, errors.InviteHashInvalidError):
            raise OpError("that invite link is expired or invalid")

    return await guarded(pacer, "join", target, "", go, log=log, no_wait=no_wait)


async def leave(client, pacer, chat: str) -> dict:
    entity = await resolve_chat(client, chat)
    try:
        await client.delete_dialog(entity)  # leaves groups/channels, removes 1:1 chats from the list
    except (errors.RPCError, ValueError) as e:
        pacer.record("leave", chat, None, f"error_{type(e).__name__}")
        raise OpError(f"could not leave: {type(e).__name__}: {e}")
    pacer.record("leave", chat, None, "ok")
    return {"left": describe_entity(entity)}


async def add_contact(client, user: str, first: Optional[str] = None, last: Optional[str] = None,
                      dry_run: bool = False) -> dict:
    """Add a user as a contact by @username (or other user ref).

    Sends no phone number (``phone=""``, ``add_phone_privacy_exception=False``) and never
    returns one. This is not a message, so it must not go through send pacing.
    """
    entity = await resolve_chat(client, user)
    if not isinstance(entity, types.User):
        raise OpError("that is not a user account; only people can be added as contacts")
    if entity.bot:
        raise OpError("that is a bot, not a person; bots cannot be added as contacts")
    me = await client.get_me()
    if entity.id == me.id or bool(getattr(entity, "is_self", False)):
        raise OpError("you cannot add this account to its own contacts")
    first_name = entity.first_name or "" if first is None else first
    last_name = entity.last_name or "" if last is None else last
    info = {
        "id": entity.id,
        "username": entity.username,
        "first_name": first_name,
        "last_name": last_name,
        "profile_name": title_of(entity),
        "already_contact": bool(getattr(entity, "contact", False)),
    }
    if dry_run:
        return {"dry_run": True, "would_add": info}
    try:
        await client(functions.contacts.AddContactRequest(
            id=entity,
            first_name=first_name,
            last_name=last_name,
            phone="",
            add_phone_privacy_exception=False,
        ))
    except errors.FloodWaitError as e:
        raise OpError(f"Telegram asks to wait {e.seconds}s before adding contacts", code=4)
    except (errors.RPCError, ValueError) as e:
        raise OpError(f"could not add contact: {type(e).__name__}: {e}")
    return {"added": True, "contact": info}

