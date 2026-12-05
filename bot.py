"""MongoDB Checker — send a MongoDB connection string and see what is stored and how much space is left.

Private bot: only OWNER_ID can use it. The connection string is read once, the message
containing it is deleted, and it is never written to disk. The connection stays in memory for 15 minutes. Everything is read-only."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
from typing import Dict

from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup

import explore
import report

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dbcheck")


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


missing = [n for n in ("API_ID", "API_HASH", "BOT_TOKEN", "OWNER_ID") if not env(n)]
if missing:
    sys.exit(f"Missing Config Vars: {', '.join(missing)}")

OWNER_ID = int(env("OWNER_ID"))
LIMIT_MB = int(env("STORAGE_LIMIT_MB", "512"))    # Atlas free (M0) clusters have 512 MB
bot = Client("dbcheck", api_id=int(env("API_ID")), api_hash=env("API_HASH"), bot_token=env("BOT_TOKEN"), in_memory=True)
owner = filters.user(OWNER_ID)
waiting: Dict[int, bool] = {}
busy = asyncio.Lock()
SESSION_SECONDS = 15 * 60
sessions: Dict[int, dict] = {}   # owner id -> {"client", "names": {db: [collections]}, "dbs": [db], "expires"}


def close_session(user_id: int) -> None:
    session = sessions.pop(user_id, None)
    if session:
        try:
            session["client"].close()
        except Exception:
            pass


def get_session(user_id: int):
    session = sessions.get(user_id)
    if session and session["expires"] < time.time():
        close_session(user_id)
        return None
    return session

HELP = (
    "🗄 <b>MongoDB Checker</b>\n\n"
    "/db — check a database: send the MongoDB URL (with password) and I will show every database, "
    "its collections, the number of documents, the space used and the space left.\n"
    "/db &lt;name&gt; — after the URL, show only that database\n"
    "After the report, open any database to see its fields, documents (5 at a time) and download JSON files.\n"
    "/cancel — stop\n\n"
    "🔒 Your message with the URL is deleted at once. The URL is never saved to disk; the connection stays in memory for 15 minutes and then closes. I only read; I never change data."
)


@bot.on_message(filters.private & ~owner)
async def not_allowed(_, message):
    await message.reply_text("🔒 This is a private bot.")


@bot.on_message(filters.private & owner & filters.command(["start", "help"]))
async def start(_, message):
    await message.reply_text(HELP)


@bot.on_message(filters.private & owner & filters.command("cancel"))
async def cancel(_, message):
    had = waiting.pop(message.from_user.id, None) or sessions.get(message.from_user.id)
    close_session(message.from_user.id)
    await message.reply_text("✖️ Cancelled. The connection was closed." if had else "Nothing to cancel.")


@bot.on_message(filters.private & owner & filters.command("db"))
async def db_command(_, message):
    detail = message.command[1] if len(message.command) > 1 else None
    waiting[message.from_user.id] = detail or True
    await message.reply_text(
        "🔗 Send the <b>MongoDB URL</b> now (the full <code>mongodb+srv://user:password@…</code> string).\n"
        "I will delete your message right after reading it.  /cancel to stop."
    )


@bot.on_message(filters.private & owner & filters.text & ~filters.command(["start", "help", "cancel", "db"]))
async def receive_url(_, message):
    state = waiting.get(message.from_user.id)
    if not state:
        await message.reply_text("Send /db to check a database.")
        return
    uri = (message.text or "").strip()
    try:
        await message.delete()                      # remove the password from the chat
    except Exception:
        pass
    if not uri.startswith(("mongodb://", "mongodb+srv://")):
        await bot.send_message(message.chat.id, "❌ That does not look like a MongoDB URL. It must start with <code>mongodb://</code> or <code>mongodb+srv://</code>. Send it again or /cancel.")
        return
    waiting.pop(message.from_user.id, None)
    detail = state if isinstance(state, str) else None
    status = await bot.send_message(message.chat.id, "⏳ Connecting and reading the database…")
    async with busy:
        close_session(message.from_user.id)
        client = None
        try:
            client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=15000, connectTimeoutMS=15000)
            default = None
            try:
                default = client.get_default_database().name
            except Exception:
                pass
            databases = await asyncio.wait_for(report.collect(client, LIMIT_MB, default), timeout=120)
            pages = report.render(databases, LIMIT_MB, detail)
        except Exception as exc:
            if client is not None:
                client.close()
            reason = report.redact(f"{type(exc).__name__}: {exc}", uri)[:400]
            await status.edit_text(
                "❌ <b>Could not read the database.</b>\n"
                "Check the password (special characters must be URL-encoded), the user rights, and that "
                "<b>Network Access</b> in Atlas allows <code>0.0.0.0/0</code>.\n\n"
                f"<code>{reason}</code>"
            )
            return
    shown = [d for d in databases if detail is None or d.name == detail]
    sessions[message.from_user.id] = {
        "client": client, "dbs": [d.name for d in shown],
        "names": {d.name: [c.name for c in d.collections] for d in shown},
        "expires": time.time() + SESSION_SECONDS,
    }
    await status.edit_text(pages[0])
    for page in pages[1:]:
        await bot.send_message(message.chat.id, page)
    await bot.send_message(
        message.chat.id,
        "👇 <b>Open any database to see what is inside it</b> — fields, documents, or a JSON export.\n"
        "<i>The connection stays open for 15 minutes, then closes by itself.</i>",
        reply_markup=db_menu(sessions[message.from_user.id]),
    )


# ------------------------------------------------------------------ browsing
def db_menu(session) -> Markup:
    rows = [[Button("⬇️ Download ALL data (one file)", callback_data="xall")]]
    rows += [[Button(f"📁 {name[:40]}", callback_data=f"d:{i}")] for i, name in enumerate(session["dbs"])]
    rows.append([Button("✖️ Close connection", callback_data="close")])
    return Markup(rows)


def coll_menu(session, di: int) -> Markup:
    name = session["dbs"][di]
    rows = [[Button(f"📄 {c[:40]}", callback_data=f"c:{di}:{ci}")] for ci, c in enumerate(session["names"][name])]
    rows.append([Button("📥 Export whole database (ZIP)", callback_data=f"xd:{di}")])
    rows.append([Button("⬅️ Back", callback_data="home")])
    return Markup(rows)


def one_menu(di: int, ci: int, page: int = 0, has_next: bool = False) -> Markup:
    rows = [
        [Button("🧬 Fields", callback_data=f"f:{di}:{ci}"), Button("📄 Documents", callback_data=f"s:{di}:{ci}:0")],
        [Button("📥 Export JSON", callback_data=f"e:{di}:{ci}")],
    ]
    nav = []
    if page > 0:
        nav.append(Button("◀️ Previous", callback_data=f"s:{di}:{ci}:{page - 1}"))
    if has_next:
        nav.append(Button("Next ▶️", callback_data=f"s:{di}:{ci}:{page + 1}"))
    if nav:
        rows.insert(1, nav)
    rows.append([Button("⬅️ Back", callback_data=f"d:{di}")])
    return Markup(rows)


@bot.on_callback_query(owner)
async def browse(_, query):
    user_id = query.from_user.id
    session = get_session(user_id)
    parts = query.data.split(":")
    action = parts[0]
    if action == "close":
        close_session(user_id)
        await query.message.edit_text("🔒 Connection closed. Send /db to check again.")
        return
    if session is None:
        await query.answer("Session expired. Send /db again.", show_alert=True)
        return
    session["expires"] = time.time() + SESSION_SECONDS
    try:
        if action == "home":
            await query.message.edit_text("👇 <b>Open any database</b>", reply_markup=db_menu(session))
        elif action == "d":
            di = int(parts[1])
            name = session["dbs"][di]
            await query.message.edit_text(f"📁 <b>{name}</b>\nChoose a collection.", reply_markup=coll_menu(session, di))
        elif action == "c":
            di, ci = int(parts[1]), int(parts[2])
            coll = session["names"][session["dbs"][di]][ci]
            await query.message.edit_text(f"📄 <b>{coll}</b>\nWhat do you want to see?", reply_markup=one_menu(di, ci))
        elif action in ("f", "s", "e"):
            di, ci = int(parts[1]), int(parts[2])
            db_name = session["dbs"][di]
            coll_name = session["names"][db_name][ci]
            collection = session["client"][db_name][coll_name]
            if action == "f":
                for page in explore.pack(await explore.field_summary(collection)):
                    await bot.send_message(query.message.chat.id, page)
            elif action == "s":
                page_no = int(parts[3]) if len(parts) > 3 else 0
                lines, has_next = await explore.sample_pages(collection, page_no)
                chunks = explore.pack(lines)
                for chunk in chunks[:-1]:
                    await bot.send_message(query.message.chat.id, chunk)
                await bot.send_message(query.message.chat.id, chunks[-1], reply_markup=one_menu(di, ci, page_no, has_next))
            else:
                await query.answer("Preparing the export…")
                await send_export(query, collection, f"{db_name}_{coll_name}")
        elif action == "xd":
            di = int(parts[1])
            db_name = session["dbs"][di]
            await query.answer("Preparing the export…")
            await send_export(query, session["client"][db_name], db_name, session["names"][db_name])
        elif action == "xall":
            await query.answer("Preparing the full export…")
            await send_full_export(query, session)
    except Exception as exc:
        log.exception("browse failed")
        await bot.send_message(query.message.chat.id, f"❌ <code>{report.redact(type(exc).__name__ + ': ' + str(exc))[:300]}</code>")
    try:
        await query.answer()
    except Exception:
        pass


async def send_full_export(query, session) -> None:
    """Every database and collection the connection can see, split into one or more JSON files."""
    names_by_db = {name: session["names"][name] for name in session["dbs"]}
    total = sum(len(v) for v in names_by_db.values())
    status = await bot.send_message(query.message.chat.id, f"⏳ Exporting everything ({total} collections)… large data is split into parts.")
    workdir = tempfile.mkdtemp(prefix="dbcheck_")
    try:
        paths, count, parts = await explore.export_everything(session["client"], names_by_db, workdir)
        await status.edit_text(f"✅ {count:,} documents from {len(names_by_db)} database(s) in {parts} file(s). Uploading…")
        for index, path in enumerate(paths, start=1):
            tag = f" (part {index} of {parts})" if parts > 1 else ""
            await bot.send_document(
                query.message.chat.id, path,
                caption=f"⬇️ Full export{tag}\n🔒 Contains your real data. Keep it private.",
            )
        if parts > 1:
            await bot.send_message(
                query.message.chat.id,
                f"📦 All {parts} parts together hold the complete data. "
                "They were split only because Telegram limits a bot to ~50 MB per file.",
            )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def send_export(query, source, label: str, names=None) -> None:
    workdir = tempfile.mkdtemp(prefix="dbcheck_")
    try:
        if names is None:
            path = os.path.join(workdir, f"{explore.report_safe(label)}.json")
            count, complete = await explore.export_collection(source, path)
        else:
            path, count, complete = await explore.export_database(source, names, workdir, label)
        note = f"📥 {label} — {count:,} documents" + ("" if complete else "\n⚠️ Stopped at the size limit: this file is not complete.")
        await bot.send_document(query.message.chat.id, path, caption=note + "\n🔒 Contains your real data. Keep it private.")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    log.info("Starting MongoDB Checker for owner %s", OWNER_ID)
    bot.run()
