"""Looks inside collections: field summary, sample documents and JSON exports (read-only)."""
from __future__ import annotations

import html
import json
import os
import zipfile
from collections import Counter
from typing import Dict, List

from bson import json_util

import report

SAMPLE_PAGE = 5            # documents shown per page
FIELD_SCAN = 300           # documents scanned for the field summary
MAX_VALUE_CHARS = 300      # long values are shortened in chat (never in exports)
EXPORT_MAX_BYTES = 45 * 1024 * 1024   # Telegram bots can upload up to 50 MB
EXPORT_MAX_DOCS = 500_000


def type_name(value) -> str:
    return type(value).__name__


def shorten(value, limit: int = MAX_VALUE_CHARS):
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"… (+{len(value) - limit} chars)"
    if isinstance(value, dict):
        return {k: shorten(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        items = [shorten(v, limit) for v in value[:20]]
        if len(value) > 20:
            items.append(f"… (+{len(value) - 20} more)")
        return items
    return value


def doc_text(doc: dict) -> str:
    return json.dumps(json.loads(json_util.dumps(shorten(doc))), indent=1, ensure_ascii=False)


async def field_summary(collection) -> List[str]:
    counts: Counter = Counter()
    types: Dict[str, Counter] = {}
    scanned = 0
    async for doc in collection.find().limit(FIELD_SCAN):
        scanned += 1
        for key, value in doc.items():
            counts[key] += 1
            types.setdefault(key, Counter())[type_name(value)] += 1
    total = await collection.estimated_document_count()
    lines = [f"🧬 <b>{html.escape(collection.name)}</b> — {total:,} documents", f"Fields found in the first {scanned} documents:", ""]
    if not scanned:
        lines.append("The collection is empty.")
    for key, seen in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        kinds = "/".join(t for t, _ in types[key].most_common(3))
        lines.append(f"• <code>{html.escape(key)}</code> — {kinds} · in {seen}/{scanned}")
    return lines


async def sample_pages(collection, page: int):
    """(messages, has_next) for one page of documents."""
    total = await collection.estimated_document_count()
    docs = [d async for d in collection.find().skip(page * SAMPLE_PAGE).limit(SAMPLE_PAGE)]
    lines = [f"📄 <b>{html.escape(collection.name)}</b> — documents {page * SAMPLE_PAGE + 1}–{page * SAMPLE_PAGE + len(docs)} of {total:,}", ""]
    if not docs:
        lines.append("No documents here.")
    for doc in docs:
        lines.append(f"<pre>{html.escape(doc_text(doc))}</pre>")
    has_next = (page + 1) * SAMPLE_PAGE < total
    return lines, has_next


async def export_collection(collection, path: str) -> tuple[int, bool]:
    """Write every document as one JSON array. Returns (documents, complete)."""
    written, complete = 0, True
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("[\n")
        async for doc in collection.find():
            if written >= EXPORT_MAX_DOCS or handle.tell() > EXPORT_MAX_BYTES:
                complete = False
                break
            if written:
                handle.write(",\n")
            handle.write(json_util.dumps(doc, ensure_ascii=False))
            written += 1
        handle.write("\n]\n")
    return written, complete


async def export_database(db, names: List[str], workdir: str, label: str) -> tuple[str, int, bool]:
    """Zip with one JSON file per collection. Returns (path, documents, complete)."""
    zip_path = os.path.join(workdir, f"{report_safe(label)}.zip")
    total, complete = 0, True
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in names:
            part = os.path.join(workdir, f"{report_safe(name)}.json")
            count, ok = await export_collection(db[name], part)
            archive.write(part, f"{report_safe(name)}.json")
            os.remove(part)
            total += count
            complete = complete and ok
            if os.path.getsize(zip_path) > EXPORT_MAX_BYTES:
                complete = False
                break
    return zip_path, total, complete


def report_safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)[:80] or "export"


async def export_everything(client, names_by_db, path: str) -> tuple[int, bool]:
    """Write every database and collection into ONE JSON file.

    Shape: {"<database>": {"<collection>": [ ...documents... ]}}.
    Returns (documents written, complete)."""
    written, complete = 0, True
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{\n")
        first_db = True
        for db_name, colls in names_by_db.items():
            if not complete:
                break
            if not first_db:
                handle.write(",\n")
            first_db = False
            handle.write(json_util.dumps(db_name) + ": {\n")
            first_coll = True
            for coll in colls:
                if not first_coll:
                    handle.write(",\n")
                first_coll = False
                handle.write(json_util.dumps(coll) + ": [\n")
                first_doc = True
                async for doc in client[db_name][coll].find():
                    if written >= EXPORT_MAX_DOCS or handle.tell() > EXPORT_MAX_BYTES:
                        complete = False
                        break
                    if not first_doc:
                        handle.write(",\n")
                    first_doc = False
                    handle.write(json_util.dumps(doc, ensure_ascii=False))
                    written += 1
                handle.write("\n]")
                if not complete:
                    break
            handle.write("\n}")
        handle.write("\n}\n")
    return written, complete


def pack(lines: List[str]) -> List[str]:
    return report.paginate(lines)
