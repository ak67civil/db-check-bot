"""Make a fresh invite link for a channel, using a bot that is an admin of that channel.

Telegram has no way to join a channel by its ID alone, and bots can not join channels at all.
What does work is a bot that is already an admin there (with the right "Invite users via link"):
it can create a new invite link from the channel ID.  The bot token is used only for these two
Bot API calls: it is never logged or shown.
"""
from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple


def normalize_chat_id(raw: str) -> Optional[int]:
    """-1001234567890, 1001234567890 or just 1234567890 -> -1001234567890."""
    digits = raw.strip().lstrip("-")
    if not digits.isdigit():
        return None
    if len(digits) >= 13 and digits.startswith("100"):
        return -int(digits)
    return -int("100" + digits)


def _call(token: str, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            return json.load(exc)                         # Telegram explains the problem in the body
        except Exception:
            return {"ok": False, "description": f"HTTP {exc.code}"}
    except Exception:
        return {"ok": False, "description": "Could not reach Telegram"}   # never include the error text: it may hold the token


async def make_link(token: str, chat_id: int) -> Tuple[bool, str, str]:
    """(ok, channel title, invite link or Telegram's reason)."""
    info = await asyncio.to_thread(_call, token, "getChat", {"chat_id": chat_id})
    if not info.get("ok"):
        return False, "", str(info.get("description", "unknown error"))
    title = str((info.get("result") or {}).get("title") or "")
    made = await asyncio.to_thread(_call, token, "createChatInviteLink", {"chat_id": chat_id, "name": "Recovery link"})
    if not made.get("ok"):
        return False, title, str(made.get("description", "unknown error"))
    return True, title, str((made.get("result") or {}).get("invite_link", ""))


def explain(reason: str) -> str:
    low = reason.lower()
    if "chat not found" in low or "channel_private" in low or "kicked" in low:
        return ("This bot is not in that channel (or the ID is wrong). Only a bot that is an <b>admin</b> of the channel can do this.")
    if "not enough rights" in low or "admin" in low or "rights" in low:
        return "The bot is in the channel but is not an admin with the right <b>Invite users via link</b>."
    return "Telegram said: " + reason
