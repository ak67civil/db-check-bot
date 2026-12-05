"""Helpers for changing data: value parsing, insert, update and delete (used by the owner only)."""
from __future__ import annotations

import html
import json
from typing import Any, Tuple

from bson import json_util
from bson.objectid import ObjectId

UNSET = "/unset"


def parse_value(text: str) -> Any:
    """Turn a typed value into the most natural type.

    Numbers, true/false and null are detected automatically; everything else stays a string.
    Wrap a value in quotes to force a string, e.g. "123" is kept as the text 123."""
    raw = text.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    if raw[:1] in "[{":
        try:
            return json.loads(raw)
        except Exception:
            pass
    return text


def parse_id(text: str) -> Any:
    """A document _id typed by the user: ObjectId when it looks like one, otherwise a parsed value."""
    raw = text.strip()
    if len(raw) == 24 and all(c in "0123456789abcdefABCDEF" for c in raw):
        try:
            return ObjectId(raw)
        except Exception:
            pass
    return parse_value(raw)


def preview(value: Any, limit: int = 60) -> str:
    text = json_util.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    text = text if len(text) <= limit else text[:limit] + "…"
    return html.escape(text)


def doc_label(doc: dict, limit: int = 45) -> str:
    """A short one-line label for a document, built from _id and the first readable field."""
    parts = [f"_id={preview(doc.get('_id'), 24)}"]
    for key, value in doc.items():
        if key == "_id":
            continue
        parts.append(f"{html.escape(str(key))}={preview(value, 20)}")
        break
    return " · ".join(parts)[:limit]


async def insert_document(collection, document: dict) -> Any:
    result = await collection.insert_one(document)
    return result.inserted_id


async def set_field(collection, _id: Any, field: str, value: Any) -> int:
    result = await collection.update_one({"_id": _id}, {"$set": {field: value}})
    return result.modified_count


async def unset_field(collection, _id: Any, field: str) -> int:
    result = await collection.update_one({"_id": _id}, {"$unset": {field: ""}})
    return result.modified_count


async def delete_document(collection, _id: Any) -> int:
    result = await collection.delete_one({"_id": _id})
    return result.deleted_count


async def page_of_ids(collection, page: int, per_page: int = 8) -> Tuple[list, list, bool]:
    """(labels, ids, has_next) for one page of documents, newest-insertion order preserved."""
    labels, ids = [], []
    cursor = collection.find().skip(page * per_page).limit(per_page)
    async for doc in cursor:
        labels.append(doc_label(doc))
        ids.append(doc.get("_id"))
    total = await collection.estimated_document_count()
    has_next = (page + 1) * per_page < total
    return labels, ids, has_next
