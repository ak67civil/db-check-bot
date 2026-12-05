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


async def export_everything(client, names_by_db, workdir: str, max_bytes: int = EXPORT_MAX_BYTES):
    """Every database and collection in JSON files, split across parts so each stays under
    Telegram's upload limit. Returns (paths, documents, parts). Nothing is ever dropped.

    Each part is a valid JSON file shaped {"<database>": {"<collection>": [ ...documents... ]}}."""
    paths: List[str] = []
    state = {"handle": None, "db": None, "coll": None, "db_first": True, "coll_first": True, "doc_first": True}

    def open_part():
        index = len(paths) + 1
        path = os.path.join(workdir, f"all_data.part{index}.json")
        handle = open(path, "w", encoding="utf-8")
        handle.write("{")
        paths.append(path)
        state.update(handle=handle, db=None, coll=None, db_first=True, coll_first=True, doc_first=True)

    def close_part():
        handle = state["handle"]
        if handle is None:
            return
        if state["coll"] is not None:
            handle.write("\n]")
        if state["db"] is not None:
            handle.write("\n}")
        handle.write("\n}\n")
        handle.close()
        state["handle"] = None

    def ensure(db_name: str, coll: str):
        handle = state["handle"]
        if state["db"] != db_name:
            if state["coll"] is not None:
                handle.write("\n]")
                state["coll"] = None
            if state["db"] is not None:
                handle.write("\n}")
            handle.write(("" if state["db_first"] else ",") + "\n" + json_util.dumps(db_name) + ": {")
            state.update(db=db_name, db_first=False, coll_first=True)
        if state["coll"] != coll:
            if state["coll"] is not None:
                handle.write("\n]")
            handle.write(("" if state["coll_first"] else ",") + "\n" + json_util.dumps(coll) + ": [")
            state.update(coll=coll, coll_first=False, doc_first=True)

    written = 0
    open_part()
    for db_name, colls in names_by_db.items():
        for coll in colls:
            async for doc in client[db_name][coll].find():
                ensure(db_name, coll)
                state["handle"].write(("" if state["doc_first"] else ",") + "\n" + json_util.dumps(doc, ensure_ascii=False))
                state["doc_first"] = False
                written += 1
                if state["handle"].tell() > max_bytes:
                    close_part()
                    open_part()
    close_part()
    # An empty trailing part can appear when the previous document exactly filled a part.
    if len(paths) > 1 and os.path.getsize(paths[-1]) <= len('{\n}\n') + 1:
        os.remove(paths.pop())
    return paths, written, len(paths)


def pack(lines: List[str]) -> List[str]:
    return report.paginate(lines)
