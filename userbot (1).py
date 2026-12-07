"""/connect_id: look at your own Telegram account from this bot (read-only).

You give a Pyrogram session string of YOUR account.  The bot logs in with it and shows your personal
chats, bots, groups and channels, plus the ones you own or are admin in.  Tap a chat to read its latest
messages.  Nothing is ever sent, deleted or marked as read.  The only change it can make: create or
revoke an invite link, when you tap that button in a chat where you are owner or admin.

Safety: the session string lives only in memory (never saved or logged), your message with it is
deleted at once, only OWNER_ID can use this, and the login closes by itself after 30 idle minutes.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import html
import re
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup

IDLE_SECONDS = 1800
PAGE_SIZE = 8
MAX_DIALOGS = 3000
MAX_ROLE_CHECKS = 600
HISTORY_FETCH = 25
TEXT_BUDGET = 3300
IST = timedelta(hours=5, minutes=30)
HTML = ParseMode.HTML
GROUP_TYPES = ("group", "supergroup", "forum")
TITLES = {"p": "💬 Personal chats", "b": "🤖 Bots", "c": "📣 Channels", "g": "👥 Groups",
          "o": "👑 Owned by me", "a": "🛡 Admin in"}
MEDIA = {"PHOTO": "📷 photo", "VIDEO": "🎞 video", "DOCUMENT": "📎 file", "VOICE": "🎤 voice", "AUDIO": "🎵 audio",
         "STICKER": "🙂 sticker", "ANIMATION": "GIF", "VIDEO_NOTE": "⭕ video note", "LOCATION": "📍 location",
         "CONTACT": "👤 contact", "POLL": "📊 poll", "WEB_PAGE": "🔗 link"}

_users: Dict[int, Dict[str, Any]] = {}      # owner id -> logged-in account (memory only)
_waiting: Dict[int, float] = {}             # owner id -> until when a session string is expected
_cfg: Dict[str, Any] = {}


# ------------------------------------------------------------------ helpers (no Telegram needed)
def valid_session_string(text: str) -> bool:
    """A Pyrogram v2 / v1 session string: url-safe base64 of 271 (or 267) bytes. Telethon strings are not accepted."""
    if not re.fullmatch(r"[A-Za-z0-9_\-]{300,}={0,2}", text):
        return False
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return False
    return len(raw) in (267, 271)


def is_waiting(uid: int) -> bool:
    return _waiting.get(uid, 0) > time.time()


def cancel_waiting(uid: int) -> bool:
    return _waiting.pop(uid, None) is not None


def category(us: dict, cat: str) -> List[dict]:
    items = us["dialogs"]
    roles = us["roles"]
    if cat == "p":
        return sorted((d for d in items if d["type"] == "private"), key=lambda d: d["id"] != us["me_id"])   # Saved Messages first
    if cat == "b":
        return [d for d in items if d["type"] == "bot"]
    if cat == "c":
        return [d for d in items if d["type"] == "channel"]
    if cat == "g":
        return [d for d in items if d["type"] in GROUP_TYPES]
    if cat == "o":
        return [d for d in items if roles.get(d["id"]) == "owner"]
    if cat == "a":
        return [d for d in items if roles.get(d["id"]) == "admin"]
    return []


def icon(d: dict) -> str:
    return {"private": "💬", "bot": "🤖", "channel": "📣"}.get(d["type"], "👥")


def chat_label(d: dict, us: dict) -> str:
    role = {"owner": "👑 ", "admin": "🛡 "}.get(us["roles"].get(d["id"]), "")
    title = "Saved Messages" if d["id"] == us["me_id"] else d["title"]
    unread = f" · {d['unread']}" if d["unread"] else ""
    return f"{icon(d)} {role}{title[:28]}{unread}"


def fmt_time(dt) -> str:
    return f"{dt + IST:%d %b %H:%M}" if dt else ""


def sender_name(m) -> str:
    if getattr(m, "outgoing", False):
        return "You"
    user = getattr(m, "from_user", None)
    if user:
        return " ".join(x for x in (user.first_name, user.last_name) if x) or "User"
    chat = getattr(m, "sender_chat", None)
    return (chat.title if chat else None) or "?"


def render_message(m) -> str:
    parts = []
    if getattr(m, "service", None):
        parts.append("⚙️ service message")
    origin = getattr(m, "forward_sender_name", None)
    if not origin:
        fu, fc = getattr(m, "forward_from", None), getattr(m, "forward_from_chat", None)
        origin = (" ".join(x for x in (fu.first_name, fu.last_name) if x) if fu else None) or (fc.title if fc else None)
    if origin:
        parts.append(f"↪ <i>{html.escape(str(origin)[:40])}</i>")
    media = getattr(m, "media", None)
    if media:
        label = MEDIA.get(getattr(media, "name", str(media)), "attachment")
        doc = getattr(m, "document", None)
        name = getattr(doc, "file_name", None) if doc else None
        parts.append(f"[{label}{': ' + html.escape(name[:40]) if name else ''}]")
    body = str(getattr(m, "text", None) or getattr(m, "caption", None) or "").strip()
    if body:
        parts.append(html.escape(body[:350]) + ("…" if len(body) > 350 else ""))
    if not parts:
        parts.append("[empty]")
    return f"<i>{fmt_time(m.date)}</i> <b>{html.escape(sender_name(m))}</b>: " + " ".join(parts)


def pick_messages(msgs: list, budget: int = TEXT_BUDGET) -> list:
    """Newest-first messages that fit into one Telegram message: [(message, text line)]."""
    out, used = [], 0
    for m in msgs:
        line = render_message(m)
        if out and used + len(line) + 1 > budget:
            break
        out.append((m, line))
        used += len(line) + 1
    return out


def menu_view(us: dict):
    count = lambda c: len(category(us, c))
    owned = f"({count('o')})" if us["roles_done"] else ""
    admin = f"({count('a')})" if us["roles_done"] else ""
    rows = [
        [Button("⭐ Saved Messages", callback_data=f"id:o:p:0:{us['self_i']}:0")],
        [Button(f"💬 Personal ({count('p')})", callback_data="id:l:p:0"), Button(f"🤖 Bots ({count('b')})", callback_data="id:l:b:0")],
        [Button(f"📣 Channels ({count('c')})", callback_data="id:l:c:0"), Button(f"👥 Groups ({count('g')})", callback_data="id:l:g:0")],
        [Button(f"👑 Owner {owned}".strip(), callback_data="id:l:o:0"), Button(f"🛡 Admin {admin}".strip(), callback_data="id:l:a:0")],
        [Button("🔄 Reload chats", callback_data="id:r"), Button("🔌 Disconnect", callback_data="id:x")],
    ]
    handle = f" @{us['username']}" if us["username"] else ""
    text = (f"✅ <b>{html.escape(us['name'])}</b>{handle} · <code>{us['me_id']}</code>\n"
            f"{len(us['dialogs'])} chats loaded. I never send, delete or mark anything as read. "
            "The only change I can make is an invite link, when you tap the button in a chat you own or admin.\n"
            "<i>Disconnects by itself after 30 idle minutes.</i>")
    return text, Markup(rows)


def list_view(us: dict, cat: str, page: int):
    items = category(us, cat)
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    rows = [[Button(chat_label(d, us), callback_data=f"id:o:{cat}:{page}:{d['i']}:0")] for d in chunk]
    nav = []
    if page > 0:
        nav.append(Button("◀️ Prev", callback_data=f"id:l:{cat}:{page - 1}"))
    nav.append(Button(f"📄 {page + 1}/{pages}", callback_data=f"id:l:{cat}:{page}"))
    if page < pages - 1:
        nav.append(Button("Next ▶️", callback_data=f"id:l:{cat}:{page + 1}"))
    rows.append(nav)
    rows.append([Button("🏠 Menu", callback_data="id:m")])
    text = f"<b>{TITLES[cat]}</b> — {len(items)} chats\n" + ("Tap a chat to read it." if items else "Nothing here.")
    return text, Markup(rows)


# ------------------------------------------------------------------ talking to Telegram
async def _stop(client) -> None:
    try:
        await client.stop()
    except Exception:
        pass


async def stop_user(uid: int) -> None:
    us = _users.pop(uid, None)
    if us:
        await _stop(us["client"])


def get_us(uid: int) -> Optional[dict]:
    us = _users.get(uid)
    if us and us["expires"] < time.time():
        _users.pop(uid, None)
        asyncio.create_task(_stop(us["client"]))
        return None
    return us


async def _watch(uid: int, client) -> None:
    """Close the login by itself when nobody uses it."""
    while True:
        await asyncio.sleep(60)
        us = _users.get(uid)
        if not us or us["client"] is not client:
            return
        if us["expires"] < time.time():
            _users.pop(uid, None)
            await _stop(client)
            return


async def load_dialogs(us: dict, progress) -> None:
    items: List[dict] = []
    async for d in us["client"].get_dialogs(limit=MAX_DIALOGS):
        c = d.chat
        if c is None:
            continue
        name = c.title or " ".join(x for x in (c.first_name, c.last_name) if x) or str(c.id)
        items.append({"id": c.id, "type": c.type.name.lower(), "title": name, "username": c.username,
                      "unread": d.unread_messages_count or 0, "creator": bool(getattr(c, "is_creator", False))})
        if len(items) % 100 == 0:
            await progress(len(items))
    if not any(item["id"] == us["me_id"] for item in items):
        items.append({"id": us["me_id"], "type": "private", "title": "Saved Messages", "username": None, "unread": 0, "creator": False})
    for number, item in enumerate(items):
        item["i"] = number
        if item["id"] == us["me_id"]:
            us["self_i"] = number
    us["dialogs"], us["roles"], us["roles_done"] = items, {}, False


async def compute_roles(us: dict, progress) -> None:
    """Which groups and channels are owned by you / where you are admin (one small check per chat)."""
    targets = [d for d in us["dialogs"] if d["type"] in GROUP_TYPES + ("channel",)][:MAX_ROLE_CHECKS]
    gate = asyncio.Semaphore(8)
    done = [0]

    async def one(d: dict) -> None:
        if d["creator"]:
            us["roles"][d["id"]] = "owner"
        else:
            async with gate:
                for _ in range(3):
                    try:
                        member = await us["client"].get_chat_member(d["id"], "me")
                        us["roles"][d["id"]] = {"OWNER": "owner", "ADMINISTRATOR": "admin"}.get(member.status.name, "member")
                        break
                    except FloodWait as wait:
                        await asyncio.sleep(int(getattr(wait, "value", None) or getattr(wait, "x", 5)) + 1)
                    except Exception:
                        us["roles"][d["id"]] = "unknown"
                        break
        done[0] += 1
        if done[0] % 25 == 0:
            await progress(done[0], len(targets))

    await asyncio.gather(*(one(d) for d in targets))
    us["roles_done"] = True


async def ensure_role(us: dict, d: dict) -> Optional[str]:
    """owner / admin / member / unknown for one group or channel (cached)."""
    role = us["roles"].get(d["id"])
    if role is None and d["type"] in GROUP_TYPES + ("channel",):
        try:
            member = await us["client"].get_chat_member(d["id"], "me")
            role = {"OWNER": "owner", "ADMINISTRATOR": "admin"}.get(member.status.name, "member")
        except Exception:
            role = "unknown"
        us["roles"][d["id"]] = role
    return role


async def open_chat(message, us: dict, cat: str, page: int, i: int, offset: int, show) -> None:
    d = us["dialogs"][i]
    role = await ensure_role(us, d)
    msgs = [m async for m in us["client"].get_chat_history(d["id"], limit=HISTORY_FETCH, offset_id=offset)]
    picked = pick_messages(msgs)
    handle = f" @{d['username']}" if d["username"] else ""
    head = f"{icon(d)} <b>{html.escape('Saved Messages' if d['id'] == us['me_id'] else d['title'])}</b>{handle}"
    if offset:
        head += " — older messages"
    body = "\n".join(line for _, line in reversed(picked)) if picked else ("No older messages." if offset else "No messages.")
    rows = []
    if picked and (len(picked) < len(msgs) or len(msgs) == HISTORY_FETCH):
        rows.append([Button("⬆️ Older", callback_data=f"id:o:{cat}:{page}:{i}:{picked[-1][0].id}")])
    if role in ("owner", "admin"):
        rows.append([Button("🔗 Create invite link", callback_data=f"id:k:{cat}:{page}:{i}:n"),
                     Button("🔗 Link + approval", callback_data=f"id:k:{cat}:{page}:{i}:j")])
    rows.append([Button("🔄 Latest", callback_data=f"id:o:{cat}:{page}:{i}:0"), Button("ℹ️ Info", callback_data=f"id:i:{cat}:{page}:{i}")])
    rows.append([Button("⬅️ Back", callback_data=f"id:l:{cat}:{page}"), Button("🏠 Menu", callback_data="id:m")])
    await show(message, f"{head}\n\n{body}", reply_markup=Markup(rows), parse_mode=HTML)


async def chat_info(message, us: dict, cat: str, page: int, i: int, show) -> None:
    d = us["dialogs"][i]
    lines = [f"{icon(d)} <b>{html.escape(d['title'])}</b>", f"Type: {d['type']}", f"ID: <code>{d['id']}</code>"]
    if d["username"]:
        lines.append(f"Username: @{d['username']}")
    role = await ensure_role(us, d)
    if role:
        lines.append(f"My role: {role}")
    try:
        chat = await us["client"].get_chat(d["id"])
        if getattr(chat, "members_count", None):
            lines.append(f"Members: {chat.members_count:,}")
        about = getattr(chat, "description", None) or getattr(chat, "bio", None)
        if about:
            lines.append("About: " + html.escape(str(about)[:300]))
    except Exception:
        pass
    rows = [[Button("⬅️ Back to chat", callback_data=f"id:o:{cat}:{page}:{i}:0")], [Button("🏠 Menu", callback_data="id:m")]]
    await show(message, "\n".join(lines), reply_markup=Markup(rows), parse_mode=HTML)


LINK_ERRORS = {
    "ChatAdminRequired": "You are not allowed to invite users via link in this chat (you need that admin right).",
    "ChatAdminInviteRequired": "You are not allowed to invite users via link in this chat (you need that admin right).",
    "ChannelPrivate": "This chat is not available to your account any more.",
    "PeerIdInvalid": "This chat is not available to your account any more.",
}


async def make_link(message, us: dict, cat: str, page: int, i: int, join_request: bool, show) -> None:
    d = us["dialogs"][i]
    back = [[Button("⬅️ Back to chat", callback_data=f"id:o:{cat}:{page}:{i}:0")], [Button("🏠 Menu", callback_data="id:m")]]
    if await ensure_role(us, d) not in ("owner", "admin"):
        await show(message, "❌ You are not owner or admin here.", reply_markup=Markup(back), parse_mode=HTML)
        return
    try:
        link = await us["client"].create_chat_invite_link(d["id"], name="Created from bot", creates_join_request=True if join_request else None)
    except Exception as exc:
        reason = LINK_ERRORS.get(type(exc).__name__, f"Telegram refused ({type(exc).__name__}).")
        await show(message, f"❌ {reason}", reply_markup=Markup(back), parse_mode=HTML)
        return
    us["links"][d["id"]] = link.invite_link
    rows = [[Button("🗑 Revoke this link", callback_data=f"id:v:{cat}:{page}:{i}")]] + back
    kind = "Anyone who opens it must be approved by an admin." if join_request else "Anyone with it can join."
    await show(message, f"✅ New invite link for <b>{html.escape(d['title'])}</b>:\n\n{html.escape(link.invite_link)}\n\n{kind}\n"
                        "<i>It works until you revoke it (button below, or in the chat's invite links).</i>",
               reply_markup=Markup(rows), parse_mode=HTML)


async def revoke_link(message, us: dict, cat: str, page: int, i: int, show) -> None:
    d = us["dialogs"][i]
    back = Markup([[Button("⬅️ Back to chat", callback_data=f"id:o:{cat}:{page}:{i}:0")], [Button("🏠 Menu", callback_data="id:m")]])
    link = us["links"].get(d["id"])
    if not link:
        await show(message, "No link made in this session to revoke.", reply_markup=back, parse_mode=HTML)
        return
    try:
        await us["client"].revoke_chat_invite_link(d["id"], link)
    except Exception as exc:
        await show(message, f"❌ Could not revoke ({type(exc).__name__}).", reply_markup=back, parse_mode=HTML)
        return
    us["links"].pop(d["id"], None)
    await show(message, f"🗑 Link revoked for <b>{html.escape(d['title'])}</b>. It does not work any more.", reply_markup=back, parse_mode=HTML)


# ------------------------------------------------------------------ handlers
LOGIN_ERRORS = {
    "AuthKeyUnregistered": "This session was logged out or revoked. Make a new session string.",
    "SessionRevoked": "This session was revoked. Make a new session string.",
    "SessionExpired": "This session expired. Make a new session string.",
    "UserDeactivated": "This Telegram account is deactivated.",
    "UserDeactivatedBan": "This Telegram account is banned.",
    "AuthKeyDuplicated": "This session string is being used somewhere else at the same time. Stop the other place, or make a new string.",
}


async def on_session_text(message) -> None:
    """The owner sent the session string after /connect_id."""
    bot = _cfg["bot"]
    uid = message.from_user.id
    cancel_waiting(uid)
    text = (message.text or "").strip()
    try:
        await message.delete()                          # the string is a password: remove it from the chat
        deleted = True
    except Exception:
        deleted = False
    chat_id = message.chat.id
    note = "" if deleted else "\n⚠️ I could not delete your message. Please delete it yourself now."
    if not valid_session_string(text):
        await bot.send_message(chat_id, "❌ That is not a <b>Pyrogram</b> session string (Telethon strings do not work). "
                                        "Send /connect_id and try again." + note)
        return
    status = await bot.send_message(chat_id, "⏳ Logging in…" + note)
    await stop_user(uid)
    client = Client(f"user{uid}", api_id=_cfg["api_id"], api_hash=_cfg["api_hash"], session_string=text,
                    in_memory=True, no_updates=True)
    try:
        await asyncio.wait_for(client.start(), timeout=60)
        me = await client.get_me()
    except Exception as exc:
        await _stop(client)
        reason = LOGIN_ERRORS.get(type(exc).__name__, f"Could not log in ({type(exc).__name__}).")
        await _cfg["show"](status, f"❌ {reason}")
        return
    us = {"client": client, "me_id": me.id, "name": " ".join(x for x in (me.first_name, me.last_name) if x) or "Me",
          "username": me.username, "dialogs": [], "self_i": 0, "roles": {}, "roles_done": False, "links": {}, "expires": time.time() + IDLE_SECONDS}
    _users[uid] = us
    us["watch"] = asyncio.create_task(_watch(uid, client))

    async def progress(count: int) -> None:
        await _cfg["soft"](status, f"⏳ Loading your chats… {count}")

    try:
        await load_dialogs(us, progress)
    except Exception as exc:
        await stop_user(uid)
        await _cfg["show"](status, f"❌ Logged in, but could not read your chats ({type(exc).__name__}).")
        return
    view, markup = menu_view(us)
    await _cfg["show"](status, view, reply_markup=markup, parse_mode=HTML)


def register(bot, owner, api_id: int, api_hash: str, show, soft) -> None:
    """Add /connect_id, /disconnect_id and the buttons to the bot. `show` edits (or resends) a message, `soft` edits progress text."""
    _cfg.update(bot=bot, api_id=api_id, api_hash=api_hash, show=show, soft=soft)

    @bot.on_message(filters.private & owner & filters.command("connect_id"))
    async def connect_id(_, message):
        uid = message.from_user.id
        us = get_us(uid)
        if us:
            us["expires"] = time.time() + IDLE_SECONDS
            view, markup = menu_view(us)
            await message.reply_text(view, reply_markup=markup, parse_mode=HTML)
            return
        _waiting[uid] = time.time() + 600
        await message.reply_text(
            "🔐 Send your <b>Pyrogram session string</b> now (made with the same API ID / API HASH as this bot is best).\n\n"
            "• I delete your message right away. The string is kept only in memory, never saved or logged.\n"
            "• Whoever has this string controls your account, so use it only on your own bot.\n"
            "• Do not use the same string in another place at the same time.\n"
            "• I only read your chats. The one change I can make is an invite link, when you tap that button in a chat you own or admin. To end the login for good: Telegram → Settings → Devices → terminate that session.\n\n"
            "/cancel to stop.", parse_mode=HTML)

    @bot.on_message(filters.private & owner & filters.command("disconnect_id"))
    async def disconnect_id(_, message):
        had = _users.get(message.from_user.id) is not None
        await stop_user(message.from_user.id)
        await message.reply_text("🔌 Disconnected. The session string is gone from memory." if had else "You are not connected.")

    @bot.on_callback_query(owner & filters.regex(r"^id:"))
    async def id_callback(_, query):
        uid = query.from_user.id
        us = get_us(uid)
        if not us:
            await query.answer("Not connected, or the login expired. Send /connect_id", show_alert=True)
            return
        us["expires"] = time.time() + IDLE_SECONDS
        parts = query.data.split(":")
        action = parts[1]
        message = query.message
        try:
            if action == "m":
                view, markup = menu_view(us)
                await show(message, view, reply_markup=markup, parse_mode=HTML)
            elif action == "l":
                cat, page = parts[2], int(parts[3])
                if cat in ("o", "a") and not us["roles_done"]:
                    await show(message, "🔎 Checking your roles in your groups and channels…", parse_mode=HTML)

                    async def progress(done, total):
                        await soft(message, f"🔎 Checking your roles… {done}/{total}")

                    await compute_roles(us, progress)
                view, markup = list_view(us, cat, page)
                await show(message, view, reply_markup=markup, parse_mode=HTML)
            elif action in ("o", "i"):
                i = int(parts[4])
                if i >= len(us["dialogs"]):
                    await query.answer("This list is old. Press 🔄 Reload chats.", show_alert=True)
                    return
                if action == "o":
                    await open_chat(message, us, parts[2], int(parts[3]), i, int(parts[5]), show)
                else:
                    await chat_info(message, us, parts[2], int(parts[3]), i, show)
            elif action in ("k", "v"):
                i = int(parts[4])
                if i >= len(us["dialogs"]):
                    await query.answer("This list is old. Press 🔄 Reload chats.", show_alert=True)
                    return
                if action == "k":
                    await make_link(message, us, parts[2], int(parts[3]), i, parts[5] == "j", show)
                else:
                    await revoke_link(message, us, parts[2], int(parts[3]), i, show)
            elif action == "r":
                await show(message, "⏳ Reloading your chats…", parse_mode=HTML)

                async def progress(count):
                    await soft(message, f"⏳ Reloading your chats… {count}")

                await load_dialogs(us, progress)
                view, markup = menu_view(us)
                await show(message, view, reply_markup=markup, parse_mode=HTML)
            elif action == "x":
                await stop_user(uid)
                await show(message, "🔌 Disconnected. The session string is gone from memory.")
        except Exception as exc:
            await query.answer(f"Error: {type(exc).__name__}", show_alert=True)
            return
        await query.answer()
