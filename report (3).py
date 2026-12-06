"""Collects MongoDB usage figures and turns them into readable Telegram messages."""
from __future__ import annotations

import html
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import List, Optional


SYSTEM_DATABASES = {"admin", "local", "config"}
MESSAGE_LIMIT = 3900


@dataclass
class CollectionInfo:
    name: str
    documents: int
    data_bytes: int
    index_bytes: int


@dataclass
class DatabaseInfo:
    name: str
    data_bytes: int = 0
    storage_bytes: int = 0
    index_bytes: int = 0
    collections: List[CollectionInfo] = field(default_factory=list)

    @property
    def used_bytes(self) -> int:
        return self.storage_bytes + self.index_bytes


def human(size: float) -> str:
    size = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def redact(text: str, secret: str = "") -> str:
    """Remove passwords and the connection string from any error text."""
    text = re.sub(r"mongodb(\+srv)?://\S+", "mongodb://<hidden>", text)
    if secret:
        text = text.replace(secret, "<hidden>")
    return text


def bar(percent: float, width: int = 12) -> str:
    filled = max(0, min(width, round(width * percent / 100)))
    return "█" * filled + "░" * (width - filled)


async def collect(client, limit_mb: int, only_default: Optional[str] = None) -> List[DatabaseInfo]:
    """Read sizes of every database the user may see (read-only commands)."""
    names: List[str] = []
    try:
        listing = await client.list_database_names()
        names = [n for n in listing if n not in SYSTEM_DATABASES]
    except Exception:
        if only_default:
            names = [only_default]
        else:
            raise
    result: List[DatabaseInfo] = []
    for name in sorted(names):
        db = client[name]
        info = DatabaseInfo(name)
        try:
            stats = await db.command("dbStats")
            info.data_bytes = int(stats.get("dataSize", 0))
            info.storage_bytes = int(stats.get("storageSize", 0))
            info.index_bytes = int(stats.get("indexSize", 0))
        except Exception:
            pass
        try:
            collections = await db.list_collection_names()
        except Exception:
            collections = []
        for coll in sorted(collections):
            try:
                cs = await db.command("collStats", coll)
                info.collections.append(CollectionInfo(
                    coll, int(cs.get("count", 0)), int(cs.get("size", 0)), int(cs.get("totalIndexSize", 0))))
            except Exception:
                try:
                    count = await db[coll].estimated_document_count()
                except Exception:
                    count = 0
                info.collections.append(CollectionInfo(coll, int(count), 0, 0))
        result.append(info)
    return result


def render(databases: List[DatabaseInfo], limit_mb: int, detail: Optional[str] = None) -> List[str]:
    """Telegram-sized HTML messages. `detail` limits the report to one database."""
    limit = limit_mb * 1024 * 1024
    used = sum(d.used_bytes for d in databases)
    percent = (used / limit * 100) if limit else 0
    free = max(0, limit - used)
    lines = [
        "🗄 <b>MongoDB report</b>",
        "",
        f"<b>Used:</b> {human(used)} of {human(limit)} ({percent:.1f}%)",
        f"{bar(percent)}  <b>Free:</b> {human(free)}",
        f"<b>Databases:</b> {len(databases)}",
    ]
    if percent >= 90:
        lines.append("⚠️ Storage is almost full.")
    chosen = [d for d in databases if detail is None or d.name == detail]
    for d in sorted(chosen, key=lambda x: -x.used_bytes):
        docs = sum(c.documents for c in d.collections)
        lines += ["", f"📁 <b>{html.escape(d.name)}</b> — {human(d.used_bytes)} · {docs:,} documents · {len(d.collections)} collections"]
        for c in sorted(d.collections, key=lambda x: -(x.data_bytes + x.index_bytes)):
            lines.append(f"   • <code>{html.escape(c.name)}</code> — {c.documents:,} docs · {human(c.data_bytes)}")
    if not chosen:
        lines += ["", "No database found with that name."]
    return paginate(lines)


def paginate(lines: List[str]) -> List[str]:
    pages, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > MESSAGE_LIMIT:
            pages.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        pages.append(current)
    return pages


async def live_connections(client) -> Optional[List[str]]:
    """Who is connected to the cluster right now (by IP and driver). None when the cluster does not allow it."""
    try:
        cursor = client.admin.aggregate([{"$currentOp": {"allUsers": True, "idleConnections": True}}])
        ops = [op async for op in cursor]
    except Exception:
        return None
    groups: Counter = Counter()
    for op in ops:
        address = str(op.get("client") or "")
        if not address:
            continue
        meta = op.get("clientMetadata") or {}
        app = (meta.get("application") or {}).get("name") or (meta.get("driver") or {}).get("name") or "unknown"
        groups[(address.rsplit(":", 1)[0], app)] += 1
    return [f"   • <code>{html.escape(ip)}</code> — {html.escape(app)} · {n} connection(s)"
            for (ip, app), n in groups.most_common(15)]


def render_bots(bots: list, live: Optional[List[str]], stats: Optional[dict] = None) -> List[str]:
    """The bots found in the database (a bot = a saved bot token / bot document, not a database)."""
    lines = ["🤖 <b>Bots connected to this database</b>", "", f"<b>Bots found:</b> {len(bots)}"]
    if stats and stats.get("collections"):
        note = f"🔎 Checked {stats['collections']} collections in {stats['databases']} databases"
        if stats.get("capped"):
            note += " (the cluster is big, only the first ones were checked)"
        lines.append(note)
    for number, b in enumerate(bots, start=1):
        who = f"@{html.escape(b['username'])}" if b.get("username") else html.escape(b["name"])
        extra = f" — {html.escape(b['name'])}" if b.get("username") and b["name"] != b["username"] else ""
        lines += ["", f"{number}. 🤖 <b>{who}</b>{extra}"]
        meta = []
        if b.get("id"):
            meta.append(f"🆔 <code>{html.escape(str(b['id']))}</code>")
        meta.append(f"📁 {html.escape(b['db'])} › {html.escape(b['coll'])}")
        lines.append("   " + " · ".join(meta))
        if b.get("ok") is False:
            lines.append("   ⚠️ Token is not working (revoked or wrong) — name taken from the database")
    lines.append("")
    if live is None:
        lines.append("ℹ️ Live connection list is not available on this cluster (Atlas free tier blocks it).")
    elif live:
        lines.append("🔌 <b>Connected right now</b> (includes this checker):")
        lines += live
    else:
        lines.append("🔌 No live connections reported right now.")
    return paginate(lines)
