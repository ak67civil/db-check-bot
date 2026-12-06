"""Finds the bots that are saved inside the database.

A database name is not a bot (it is often just a topic), so databases are never counted as bots.
Instead the collections are sampled; a document that holds a Telegram bot token (123456:ABC...)
anywhere inside it (also nested in sub-documents, lists or longer text) is one bot.  The username
comes from Telegram (getMe) when the token still works, otherwise from a name field of the
document.  Tokens are used only for that one call: they are never shown, logged or kept.
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

TOKEN_RE = re.compile(r"(?<![0-9A-Za-z])(\d{6,12}:[A-Za-z0-9_-]{30,45})(?![A-Za-z0-9_-])")
NAME_KEYS = ("username", "bot_username", "user_name", "bot_name", "name", "first_name", "title")
SKIP_DBS = {"admin", "local"}
HEAD_DOCS = 20            # documents looked at to decide whether a collection holds bots
MAX_DOCS = 100            # documents read from a collection that holds bots
MAX_BOTS = 60
MAX_COLLECTIONS = 400
MAX_DEPTH = 4


def find_token_ctx(value: Any, depth: int = 0) -> Tuple[Optional[str], Optional[dict]]:
    """(token, the dict that holds it) found anywhere inside a document, or (None, None)."""
    if depth > MAX_DEPTH:
        return None, None
    if isinstance(value, dict):
        for item in value.values():                       # plain fields first
            if isinstance(item, str) and len(item) <= 400:
                match = TOKEN_RE.search(item)
                if match:
                    return match.group(1), value
        for item in value.values():
            if isinstance(item, (dict, list)):
                token, holder = find_token_ctx(item, depth + 1)
                if token:
                    return token, holder or value
    elif isinstance(value, list):
        for item in value[:50]:
            if isinstance(item, str) and len(item) <= 400:
                match = TOKEN_RE.search(item)
                if match:
                    return match.group(1), None
            elif isinstance(item, (dict, list)):
                token, holder = find_token_ctx(item, depth + 1)
                if token:
                    return token, holder
    return None, None


def find_token(doc: dict) -> Optional[str]:
    return find_token_ctx(doc)[0]


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not TOKEN_RE.search(value) and len(value) <= 80


def guess_name(doc: dict, holder: Optional[dict] = None) -> str:
    for source in (holder, doc):
        if not isinstance(source, dict):
            continue
        lower = {str(k).lower(): v for k, v in source.items()}
        for key in NAME_KEYS:
            if _is_name(lower.get(key)):
                return lower[key].strip().lstrip("@")[:40]
    for source in (holder, doc):
        if isinstance(source, dict):
            for key, value in source.items():
                if key != "_id" and _is_name(value):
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


async def _resolve(bots: List[Dict[str, Any]]) -> None:
    """Fill in username and name from Telegram, then throw the tokens away."""
    semaphore = asyncio.Semaphore(5)

    async def one(bot: Dict[str, Any]) -> None:
        token = bot.get("token")
        if not token:
            return
        async with semaphore:
            me = await get_me(token)
        if me:
            bot["username"] = me.get("username")
            bot["name"] = me.get("first_name") or bot["name"]
            bot["ok"] = True
        else:
            bot["ok"] = False

    await asyncio.gather(*(one(b) for b in bots))
    for bot in bots:
        bot.pop("token", None)


async def scan(client, names_by_db: Dict[str, List[str]], dbs: List[str], stats: Optional[dict] = None) -> List[Dict[str, Any]]:
    stats = stats if stats is not None else {}
    targets = [(db, coll) for db in dbs if db not in SKIP_DBS for coll in names_by_db.get(db, [])]
    stats.update(databases=len({db for db, _ in targets}), collections=min(len(targets), MAX_COLLECTIONS),
                 capped=len(targets) > MAX_COLLECTIONS)
    targets = targets[:MAX_COLLECTIONS]
    found: List[Dict[str, Any]] = []
    seen = set()
    gate = asyncio.Semaphore(8)

    async def check(db: str, coll: str) -> None:
        async with gate:
            try:
                collection = client[db][coll]
                head = [d async for d in collection.find().limit(HEAD_DOCS)]
                if not any(find_token(d) for d in head):
                    return
                docs = head if len(head) < HEAD_DOCS else [d async for d in collection.find().limit(MAX_DOCS)]
            except Exception:
                return
        for doc in docs:
            token, holder = find_token_ctx(doc)
            if not token or token in seen or len(found) >= MAX_BOTS:
                continue
            seen.add(token)
            found.append({"token": token, "name": guess_name(doc, holder), "db": db, "coll": coll,
                          "username": None, "id": token.split(":")[0], "ok": None})

    await asyncio.gather(*(check(db, coll) for db, coll in targets))
    found.sort(key=lambda b: (b["db"].lower(), b["coll"].lower(), b["name"].lower()))
    await _resolve(found)
    return found


async def from_collection(collection, db: str, coll: str) -> List[Dict[str, Any]]:
    """The owner told us which collection holds bots: every document there is one bot."""
    bots = []
    async for doc in collection.find().limit(MAX_DOCS):
        token, holder = find_token_ctx(doc)
        bots.append({"token": token, "name": guess_name(doc, holder), "db": db, "coll": coll, "username": None,
                     "id": token.split(":")[0] if token else None, "ok": None})
    await _resolve(bots)
    return bots
