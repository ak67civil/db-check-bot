"""Premium helper: finds a bot's premium collection, copies its existing format and builds the write.

Every bot stores premium users a little differently (user_id / id / _id, expiry as a date, a unix
time, a text date ...).  So the helper looks at documents that are already in the collection and
copies that format.  Nothing is written until the owner presses the Confirm button.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Any, Dict, Optional, Tuple

from bson import json_util

HINTS = ("premium", "prem", "vip", "paid", "subscri")
USER_KEYS = ("user_id", "userid", "user", "uid", "chat_id", "telegram_id", "tg_id", "id")
EXPIRY_KEYS = (
    "expiry", "expires", "expire", "expiry_date", "expire_date", "expires_at", "expire_at", "expiration",
    "expiration_date", "premium_until", "premium_expiry", "premium_expire", "valid_till", "valid_until",
    "until", "end_date", "end_time", "end", "expiry_time", "expire_time", "expiry_at",
)
DAYS_KEYS = ("days", "duration", "validity", "validity_days")
EXPIRY_PARTS = ("expir", "until", "valid", "till", "end_", "_end")
DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%d", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y", "%d/%m/%Y", "%d/%m/%Y %H:%M:%S",
)
KIND_NAMES = {
    "datetime": "date", "epoch_s": "unix seconds", "epoch_ms": "unix milliseconds",
    "iso": "ISO text date", "days": "days left",
}
IST = timedelta(hours=5, minutes=30)
MAX_DAYS = 36500


def looks_premium(name: str) -> bool:
    low = name.lower()
    return any(h in low for h in HINTS)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def classify(value: Any) -> Optional[str]:
    """How an expiry value is stored: datetime, epoch_s, epoch_ms, days, iso or str:<format>."""
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value > 1e11:
            return "epoch_ms"
        if value > 1e8:
            return "epoch_s"
        return "days"
    if isinstance(value, str):
        text = value.strip()
        for fmt in DATE_FORMATS:
            try:
                datetime.strptime(text, fmt)
                return "str:" + fmt
            except ValueError:
                pass
        try:
            datetime.fromisoformat(text)
            return "iso"
        except ValueError:
            pass
    return None


def to_datetime(value: Any, kind: Optional[str], now: datetime) -> Optional[datetime]:
    try:
        if isinstance(value, datetime):
            return _naive_utc(value)
        if kind == "epoch_s":
            return datetime.fromtimestamp(float(value), timezone.utc).replace(tzinfo=None)
        if kind == "epoch_ms":
            return datetime.fromtimestamp(float(value) / 1000, timezone.utc).replace(tzinfo=None)
        if kind == "days":
            return now + timedelta(days=float(value))
        if kind and kind.startswith("str:"):
            return datetime.strptime(str(value).strip(), kind[4:])
        if kind == "iso":
            return _naive_utc(datetime.fromisoformat(str(value).strip()))
    except Exception:
        return None
    return None


def encode(dt: datetime, kind: str, template: Any, now: datetime) -> Any:
    if kind == "datetime":
        return dt
    seconds = dt.replace(tzinfo=timezone.utc).timestamp()
    if kind == "epoch_s":
        return float(seconds) if isinstance(template, float) else int(seconds)
    if kind == "epoch_ms":
        return int(seconds * 1000)
    if kind == "days":
        return max(0, ceil((dt - now).total_seconds() / 86400))
    if kind.startswith("str:"):
        return dt.strftime(kind[4:])
    sep = " " if isinstance(template, str) and " " in template.strip() else "T"
    return dt.isoformat(sep=sep, timespec="seconds")


async def inspect(collection) -> Dict[str, Any]:
    """Look at the newest documents and work out which fields hold the user id and the expiry."""
    docs = [d async for d in collection.find().sort("_id", -1).limit(20)]
    info: Dict[str, Any] = {
        "user_key": None, "expiry_key": None, "kind": None, "template": None,
        "sample": docs[0] if docs else None, "id_is_str": False, "found": False, "empty": not docs,
    }
    if not docs:
        return info
    keys: list = []
    for doc in docs:
        for key in doc:
            if key not in keys:
                keys.append(key)
    lower = {k.lower(): k for k in keys}

    user_key = next((lower[k] for k in USER_KEYS if k in lower), None)
    if user_key is None:
        first_id = docs[0].get("_id")
        if isinstance(first_id, (int, str)) and not isinstance(first_id, bool):
            user_key = "_id"

    expiry_key = next((lower[k] for k in EXPIRY_KEYS if k in lower), None)
    if expiry_key is None:
        for key in keys:
            low = key.lower()
            if key in ("_id", user_key) or low in DAYS_KEYS:
                continue
            if any(part in low for part in EXPIRY_PARTS):
                expiry_key = key
                break

    if expiry_key:
        for doc in docs:
            value = doc.get(expiry_key)
            kind = classify(value) if value is not None else None
            if kind:
                info["kind"], info["template"] = kind, value
                break
    if user_key:
        for doc in docs:
            if doc.get(user_key) is not None:
                info["id_is_str"] = isinstance(doc[user_key], str)
                break
    info["user_key"], info["expiry_key"] = user_key, expiry_key
    info["found"] = bool(user_key and expiry_key and info["kind"])
    return info


def describe(info: Dict[str, Any]) -> str:
    """One short HTML line telling the owner what format was detected."""
    if info.get("empty"):
        return "ℹ️ This collection is empty, so I will use a default format: <code>user_id</code> + <code>expiry</code> (date). Check it in the preview."
    if info["found"]:
        kind = info["kind"]
        name = f"text date <code>{kind[4:]}</code>" if kind.startswith("str:") else KIND_NAMES.get(kind, kind)
        idtype = "text" if info["id_is_str"] else "number"
        return (f"✅ Format found from existing data: user = <code>{info['user_key']}</code> ({idtype}), "
                f"expiry = <code>{info['expiry_key']}</code> ({name}).")
    return ("⚠️ I could not fully detect the format of this collection, so missing parts use defaults "
            "(<code>user_id</code>, <code>expiry</code> as date). Check the preview carefully.")


async def find_existing(collection, info: Dict[str, Any], user_id: int) -> Tuple[Optional[dict], Any]:
    """(existing document or None, the user id value to use). Tries number and text forms."""
    key = info.get("user_key") or "user_id"
    candidates = [str(user_id), user_id] if info.get("id_is_str") else [user_id, str(user_id)]
    for value in candidates:
        doc = await collection.find_one({key: value})
        if doc is not None:
            return doc, value
    return None, candidates[0]


def plan(info: Dict[str, Any], uid_value: Any, days: int, existing: Optional[dict], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Build what will be written: extend an existing premium user or insert a new one."""
    now = now or utcnow()
    user_key = info.get("user_key") or "user_id"
    expiry_key = info.get("expiry_key") or "expiry"
    kind = info.get("kind") or "datetime"
    template = info.get("template")

    old_expiry = None
    base = now
    if existing is not None:
        old_expiry = to_datetime(existing.get(expiry_key), kind, now)
        if old_expiry and old_expiry > now:
            base = old_expiry
    new_expiry = base + timedelta(days=days)
    stored = encode(new_expiry, kind, template, now)

    result: Dict[str, Any] = {
        "uid": uid_value, "days": days, "expiry": new_expiry, "old_expiry": old_expiry,
        "user_key": user_key, "expiry_key": expiry_key,
    }
    if existing is not None:
        result.update(mode="extend", filter={"_id": existing["_id"]}, set={expiry_key: stored})
        return result

    doc: Dict[str, Any] = {}
    if user_key == "_id":
        doc["_id"] = uid_value
    else:
        doc[user_key] = uid_value
    doc[expiry_key] = stored
    sample = info.get("sample")
    if sample:
        for key, value in sample.items():
            if key in ("_id", user_key, expiry_key):
                continue
            low = key.lower()
            if isinstance(value, bool):
                doc[key] = value                                  # flags such as premium: true
            elif low in DAYS_KEYS and isinstance(value, (int, float)):
                doc[key] = days
            elif isinstance(value, datetime) and any(t in low for t in ("add", "creat", "start", "since", "join")):
                doc[key] = now
    else:
        doc.update({"days": days, "added_at": now})
    result.update(mode="new", doc=doc)
    return result


async def apply(collection, change: Dict[str, Any]) -> None:
    if change["mode"] == "extend":
        await collection.update_one(change["filter"], {"$set": change["set"]})
    else:
        await collection.insert_one(change["doc"])


def fmt_expiry(dt: Optional[datetime]) -> str:
    if dt is None:
        return "—"
    return f"{dt + IST:%d %b %Y, %I:%M %p} IST"


def preview_text(change: Dict[str, Any]) -> str:
    shown = change["doc"] if change["mode"] == "new" else {"filter": change["filter"], "$set": change["set"]}
    return json.dumps(json.loads(json_util.dumps(shown)), indent=1, ensure_ascii=False)
