"""Finds the bots that are saved inside the database.

A database name is not a bot (it is often just a topic), so databases are never counted as bots.
Instead every collection is sampled; a document that holds a Telegram bot token (123456:ABC...)
is one bot.  The username comes from Telegram (getMe) when the token still works, otherwise
from a name field of the document.  Tokens are used only for that one call: they are never shown,
logged or kept in the session.
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.request
from typing import Any, Dict, List, Optional

TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")
NAME_KEYS = ("username", "bot_username", "user_name", "bot_name", "name", "first_name", "title")
MAX_BOTS = 40
MAX_COLLECTIONS = 80


def find_token(doc: dict, depth: int = 0) -> Optional[str]:
    for value in doc.values():
        if isinstance(value, str) and TOKEN_RE.match(value.strip()):
            return value.strip()
    if depth == 0:
        for value in doc.values():
            if isinstance(value, dict):
                token = find_token(value, 1)
                if token:
                    return token
    return None


def guess_name(doc: dict) -> str:
    lower = {str(k).lower(): v for k, v in doc.items()}
    for key in NAME_KEYS:
        value = lower.get(key)
        if isinstance(value, str) and value.strip() and not TOKEN_RE.match(value.strip()):
            return value.strip().lstrip("@")[:40]
    for key, value in doc.items():
        if key != "_id" and isinstance(value, str) and value.strip() and not TOKEN_RE.match(value.strip()):
            return value.strip()[:40]
    return str(doc.get("_id"))[:40]


def label(bot: Dict[str, Any]) -> str:
    return f"@{bot['username']}" if bot.get("username") else bot["name"]


async def get_me(token: str) -> Optional[Dict[str, Any]]:
    """Ask Telegram who this token belongs to. Returns None if the token does not work."""
    def call():
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=10) as response:
            return json.load(response)
    try:
        data = await asyncio.to_thread(call)
        return data.get("result") if data.get("ok") else None
    except Exception:
        return None                                   # never log: the error text could contain the token


async def scan(client, names_by_db: Dict[str, List[str]], dbs: List[str]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    seen = set()
    checked = 0
    for db in dbs:
        for coll in names_by_db.get(db, []):
            checked += 1
            if checked > MAX_COLLECTIONS or len(found) >= MAX_BOTS:
                break
            try:
                head = [d async for d in client[db][coll].find().limit(3)]
                if not any(find_token(d) for d in head):
                    continue
                async for doc in client[db][coll].find().limit(MAX_BOTS):
                    token = find_token(doc)
                    if not token or token in seen:
                        continue
                    seen.add(token)
                    found.append({"token": token, "name": guess_name(doc), "db": db, "coll": coll,
                                  "username": None, "id": token.split(":")[0], "ok": None})
            except Exception:
                continue
    semaphore = asyncio.Semaphore(5)

    async def resolve(bot: Dict[str, Any]) -> None:
        async with semaphore:
            me = await get_me(bot["token"])
        if me:
            bot["username"] = me.get("username")
            bot["name"] = me.get("first_name") or bot["name"]
            bot["ok"] = True
        else:
            bot["ok"] = False

    await asyncio.gather(*(resolve(b) for b in found))
    for bot in found:
        bot.pop("token", None)
    return found


async def from_collection(collection, db: str, coll: str) -> List[Dict[str, Any]]:
    """The owner told us which collection holds the bots: every document there is one bot."""
    bots = []
    async for doc in collection.find().limit(MAX_BOTS):
        token = find_token(doc)
        bots.append({"name": guess_name(doc), "db": db, "coll": coll, "username": None,
                     "id": token.split(":")[0] if token else None, "ok": None})
    return bots
