"""MongoDB Checker — send a MongoDB connection string and see what is stored and how much space is left.

Private bot: only OWNER_ID can use it. The connection string is read once, the message
containing it is deleted, and it is never written to disk. The connection stays in memory for 15 minutes. Reading is read-only; data is only changed when the owner adds, edits or deletes something and confirms it."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import zipfile
from typing import Dict

from motor.motor_asyncio import AsyncIOMotorClient
from pyrogram import Client, StopTransmission, filters
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup, InputMediaDocument

import botscan
import explore
import invite
import premium
import report
import scanner
import unzipper
import userbot
import write_ops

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
waiting: Dict[int, dict] = {}   # owner id -> {"mode": "db" | "bots" | "premium", "detail": db name or None}
PREMIUM_COLLECTION = "premium_users"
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
    "/connect_bot — see <b>which bots are saved</b> in this MongoDB (found by their bot tokens; usernames come from Telegram)\n"
    "/premium — pick a bot, then send <b>user ID</b> and <b>days</b> to add or extend its premium\n"
    "/connect_id — log in to <b>your own Telegram account</b> with a session string and see your chats, channels, groups, bots and the ones you own or admin, and make invite links for those\n"
    "/disconnect_id — log out of that account from this bot\n"
    "/invite — get a new invite link of a channel from its ID (needs a bot that is an admin there): <code>/invite -1001234567890</code>\n"
    "/check_bottoken — send any file (for example your database export) and I will list the bot tokens found in it\n"
    "/check_channel_ids — same, but for channel / supergroup IDs (<code>-100…</code>)\n"
    "/check_zip — send a zip of your code and I will scan every file for bot tokens and channel IDs, and send back just those\n"
    "/unzip — send a <b>zip file</b> (up to 2 GB) and I will extract it and send back every file. "
    "Password zip: <code>/unzip yourpassword</code>\n"
    "/db — check a database: send the MongoDB URL (with password) and I will show every database, "
    "its collections, the number of documents, the space used and the space left.\n"
    "/db &lt;name&gt; — after the URL, show only that database\n"
    "After the report, open any database to see its fields, documents (5 at a time), download JSON files, "
    "and <b>add, edit or delete</b> documents.\n"
    "/done — finish adding a document · /cancel — stop\n\n"
    "🔒 Your message with the URL is deleted at once. The URL is never saved to disk; the connection stays in memory for 15 minutes and then closes. Data is changed only when you add, edit or delete and confirm it."
)


@bot.on_message(filters.private & ~owner)
async def not_allowed(_, message):
    await message.reply_text("🔒 This is a private bot.")


@bot.on_message(filters.private & owner & filters.command(["start", "help"]))
async def start(_, message):
    await message.reply_text(HELP)


@bot.on_message(filters.private & owner & filters.command("cancel"))
async def cancel(_, message):
    job = unzip_jobs.get(message.from_user.id)
    if job:
        job["cancel"] = True
        await message.reply_text("🛑 Stopping the zip job…")
        return
    if (unzip_armed.pop(message.from_user.id, None) or userbot.cancel_waiting(message.from_user.id)
            or invite_armed.pop(message.from_user.id, None) or scan_armed.pop(message.from_user.id, None)):
        await message.reply_text("✖️ Cancelled.")
        return
    running = get_session(message.from_user.id)
    if running and running.get("wizard"):
        running.pop("wizard", None)
        await message.reply_text("✖️ Cancelled. The connection is still open.")
        return
    had = waiting.pop(message.from_user.id, None) or sessions.get(message.from_user.id)
    close_session(message.from_user.id)
    await message.reply_text("✖️ Cancelled. The connection was closed." if had else "Nothing to cancel.")


@bot.on_message(filters.private & owner & filters.command("done"))
async def done_cmd(_, message):
    session = get_session(message.from_user.id)
    wizard = session.get("wizard") if session else None
    if not wizard or wizard.get("mode") != "add":
        await message.reply_text("Nothing to finish. Open a collection and press ➕ Add first.")
        return
    await finish_add(message, session, wizard)


# ------------------------------------------------------------------ /unzip
ZIP_LIMIT_MB = int(env("ZIP_LIMIT_MB", "2000"))     # Telegram lets bots send and receive files up to 2000 MB
SEND_LIMIT = 2000 * 1024 * 1024
ALBUM_FROM = 30                      # more files than this are sent as albums of 10
unzip_lock = asyncio.Lock()
unzip_armed: Dict[int, dict] = {}     # owner id -> {"password", "until"}: waiting for the zip file
unzip_jobs: Dict[int, dict] = {}      # owner id -> {"cancel": bool}: a zip being processed


def password_from(text: str):
    parts = (text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 and parts[1].strip() else None


@bot.on_message(filters.private & owner & filters.command("unzip"))
async def unzip_command(_, message):
    uid = message.from_user.id
    password = password_from(message.text or message.caption)
    replied = message.reply_to_message
    target = message if message.document else (replied if replied is not None and replied.document else None)
    if message.text and password:
        try:
            await message.delete()                    # do not leave the password in the chat
        except Exception:
            pass
    if target is not None:
        await run_unzip(message.chat.id, uid, target, password)
        return
    unzip_armed[uid] = {"password": password, "until": time.time() + 600}
    await message.reply_text(
        f"📦 Send the <b>zip file</b> now (up to {ZIP_LIMIT_MB} MB). I will extract it and send back every file.\n"
        "/cancel to stop.")


# ------------------------------------------------------------------ /check_bottoken, /check_channel_ids, /check_zip
scan_armed: Dict[int, dict] = {}     # owner id -> {"mode": "token" | "channel" | "zip", "until": ts}
SCAN_FILE_LIMIT_MB = int(env("SCAN_FILE_LIMIT_MB", "300"))


async def arm_scan(message, mode: str, prompt: str) -> None:
    scan_armed[message.from_user.id] = {"mode": mode, "until": time.time() + 600}
    await message.reply_text(prompt + "\n/cancel to stop.")


@bot.on_message(filters.private & owner & filters.command("check_bottoken"))
async def check_bottoken_command(_, message):
    await arm_scan(message, "token", "📄 Send any file (a database export, .txt, .json, code, anything) "
                                      "and I will list every bot token found in it.")


@bot.on_message(filters.private & owner & filters.command(["check_channel_ids", "check_all_channel_ids"]))
async def check_channels_command(_, message):
    await arm_scan(message, "channel", "📄 Send any file and I will list every channel / supergroup ID "
                                       "(<code>-100…</code>) found in it.")


@bot.on_message(filters.private & owner & filters.command("check_zip"))
async def check_zip_command(_, message):
    await arm_scan(message, "zip", "📦 Send the <b>zip of your code</b> and I will scan every file inside for "
                                   "bot tokens and channel IDs, and send back just those.")


async def run_scan(message, mode: str) -> None:
    doc = message.document
    chat_id = message.chat.id
    if doc.file_size and doc.file_size > SCAN_FILE_LIMIT_MB * 1024 * 1024:
        await bot.send_message(chat_id, f"❌ This file is {report.human(doc.file_size)}. The limit is {SCAN_FILE_LIMIT_MB} MB.")
        return
    status = await bot.send_message(chat_id, f"⬇️ Downloading <code>{html.escape(doc.file_name or 'file')}</code>…")
    workdir = tempfile.mkdtemp(prefix="scan_")
    path = os.path.join(workdir, doc.file_name or "file")
    try:
        await message.download(file_name=path)
        if mode == "zip":
            await safe_edit(status, "🔎 Scanning every file in the zip…", force=True)
            try:
                tokens, channels, scanned, skipped = await asyncio.to_thread(scanner.scan_zip, path)
            except zipfile.BadZipFile:
                await show(status, "❌ That is not a valid zip file.")
                return
            note = f"🔎 Checked {scanned} files in the zip" + (f" ({skipped} skipped, too big)." if skipped else ".")
        else:
            with open(path, "rb") as fh:
                text = scanner.read_text(fh.read(scanner.PER_FILE_READ * 10))
            tokens = scanner.find_tokens(text) if mode == "token" else []
            channels = scanner.find_channel_ids(text) if mode == "channel" else []
            note = ""
        if (mode == "token" and not tokens) or (mode == "channel" and not channels) or (mode == "zip" and not tokens and not channels):
            await show(status, "ℹ️ Nothing found in that file." + (f" {note}" if note else ""))
            return
        out_path = os.path.join(workdir, "scan_result.txt")
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(scanner.report(tokens, channels, note))
        await show(status, "✅ Done — see the file below.")
        await bot.send_document(chat_id, out_path, caption="🔎 Scan result")
    except Exception as exc:
        log.warning("scan failed: %s", type(exc).__name__)
        await show(status, f"❌ Something went wrong: <code>{html.escape(report.redact(str(exc))[:200])}</code>")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@bot.on_message(filters.private & owner & filters.document)
async def unzip_document(_, message):
    uid = message.from_user.id
    armed = scan_armed.get(uid)
    if armed and armed["until"] < time.time():
        scan_armed.pop(uid, None)
        armed = None
    if armed:
        scan_armed.pop(uid, None)
        await run_scan(message, armed["mode"])
        return
    armed = unzip_armed.get(uid)
    if armed and armed["until"] < time.time():
        unzip_armed.pop(uid, None)
        armed = None
    if armed:
        unzip_armed.pop(uid, None)
        await run_unzip(message.chat.id, uid, message, armed["password"])
    elif (message.document.file_name or "").lower().endswith(".zip"):
        await message.reply_text("📦 This looks like a zip. Send /unzip first, or reply /unzip to it.")


async def run_unzip(chat_id: int, uid: int, doc_message, password) -> None:
    doc = doc_message.document
    name = doc.file_name or "file.zip"
    if not (name.lower().endswith(".zip") or doc.mime_type in ("application/zip", "application/x-zip-compressed")):
        await bot.send_message(chat_id, "❌ That is not a .zip file.")
        return
    if doc.file_size and doc.file_size > ZIP_LIMIT_MB * 1024 * 1024:
        await bot.send_message(chat_id, f"❌ This zip is {report.human(doc.file_size)}. The limit is {ZIP_LIMIT_MB} MB.")
        return
    if unzip_lock.locked():
        await bot.send_message(chat_id, "⏳ Another zip is being processed. Wait for it to finish (or /cancel).")
        return
    async with unzip_lock:
        job = {"cancel": False}
        unzip_jobs[uid] = job
        workdir = tempfile.mkdtemp(prefix="unzip_")
        status = await bot.send_message(chat_id, f"⬇️ Downloading <code>{html.escape(name)}</code>…\n/cancel to stop.")
        try:
            await unzip_work(chat_id, doc_message, name, password, workdir, status, job)
        except unzipper.ZipProblem as problem:
            await show(status, f"❌ {html.escape(str(problem))}")
        except Exception as exc:
            log.warning("unzip failed: %s", type(exc).__name__)
            await show(status, f"❌ Something went wrong: <code>{html.escape(report.redact(str(exc))[:200])}</code>")
        finally:
            unzip_jobs.pop(uid, None)
            shutil.rmtree(workdir, ignore_errors=True)


_edit_state = {"until": 0.0, "last": 0.0}   # Telegram limits how often one message can be edited


def wait_seconds(wait) -> int:
    return int(getattr(wait, "value", None) or getattr(wait, "x", 5))


async def safe_edit(message, text: str, force: bool = False, **kwargs) -> None:
    """Progress text. Skipped while Telegram limits edits (and between two edits less than 8 s apart); never raises."""
    now = time.time()
    if now < _edit_state["until"] or (not force and now - _edit_state["last"] < 8):
        return
    _edit_state["last"] = now
    try:
        await message.edit_text(text, **kwargs)
    except FloodWait as wait:
        _edit_state["until"] = time.time() + wait_seconds(wait) + 1
    except Exception:
        pass


async def show(message, text: str, **kwargs) -> None:
    """Edit a message. If Telegram refuses (edit limit, message gone) send it as a new message so nothing is lost."""
    if time.time() >= _edit_state["until"]:
        try:
            await message.edit_text(text, **kwargs)
            return
        except MessageNotModified:
            return
        except FloodWait as wait:
            _edit_state["until"] = time.time() + wait_seconds(wait) + 1
        except Exception:
            pass
    try:
        await bot.send_message(message.chat.id, text, **kwargs)
    except Exception:
        pass


async def send_one(chat_id: int, rel: str, path: str, skipped: list, status) -> int:
    for _ in range(3):
        try:
            await bot.send_document(chat_id, path, caption=f"📄 <code>{html.escape(rel[-300:])}</code>")
            return 1
        except FloodWait as wait:
            await flood_sleep(wait, status)
        except Exception as exc:
            skipped.append(f"{rel} (send failed: {type(exc).__name__})")
            return 0
    skipped.append(f"{rel} (Telegram is busy, try again later)")
    return 0


async def send_chunk(chat_id: int, chunk: list, album: bool, skipped: list, status) -> int:
    """Send up to 10 files as one album, or one file as a document. An album that fails is sent file by file."""
    if album and len(chunk) > 1:
        lines = "\n".join(f"{n}. {html.escape(rel[-90:])}" for n, (rel, _) in enumerate(chunk, start=1))
        media = [InputMediaDocument(path, caption=lines if n == 0 else "") for n, (_, path) in enumerate(chunk)]
        for _ in range(3):
            try:
                await bot.send_media_group(chat_id, media)
                return len(chunk)
            except FloodWait as wait:
                await flood_sleep(wait, status)
            except Exception:
                break
    sent = 0
    for rel, path in chunk:
        sent += await send_one(chat_id, rel, path, skipped, status)
    return sent


async def flood_sleep(wait, status) -> None:
    seconds = wait_seconds(wait) + 1
    if seconds > 20:
        await safe_edit(status, f"⏳ Telegram asked me to wait {seconds} seconds. I will continue by myself.\n/cancel to stop.", force=True)
    await asyncio.sleep(seconds)


async def unzip_work(chat_id, doc_message, name, password, workdir, status, job) -> None:
    doc = doc_message.document
    mb = 1024 * 1024
    free = shutil.disk_usage(workdir).free
    if free < (doc.file_size or 0) + 200 * mb:
        raise unzipper.ZipProblem(f"Not enough disk space on the server (free {report.human(free)}, need about "
                                  f"{report.human((doc.file_size or 0) + 200 * mb)}).")

    last = [0.0]

    async def progress(current, total):
        if job["cancel"]:
            raise StopTransmission
        if time.time() - last[0] >= 10 and total:
            last[0] = time.time()
            await safe_edit(status, f"⬇️ Downloading <code>{html.escape(name)}</code>\n"
                                    f"{report.human(current)} / {report.human(total)} ({current * 100 // total}%)\n/cancel to stop.")

    zip_path = os.path.join(workdir, "input.zip")
    await doc_message.download(file_name=zip_path, progress=progress)
    if job["cancel"] or not os.path.exists(zip_path):
        await show(status, "🛑 Cancelled.")
        return

    await safe_edit(status, "📂 Checking the zip…", force=True)
    count, total = await asyncio.to_thread(unzipper.inspect, zip_path, password)
    if count == 0:
        raise unzipper.ZipProblem("The zip has no files inside.")
    if count > unzipper.MAX_FILES:
        raise unzipper.ZipProblem(f"The zip has {count} files. The limit is {unzipper.MAX_FILES} files at a time.")
    free = shutil.disk_usage(workdir).free
    if total + 100 * mb > free:
        raise unzipper.ZipProblem(f"Not enough disk space to extract: the files need {report.human(total)} "
                                  f"but only {report.human(free)} is free.")
    await safe_edit(status, f"📂 Extracting {count} files ({report.human(total)})…\n/cancel to stop.", force=True)
    root = os.path.join(workdir, "out")
    files, skipped = await asyncio.to_thread(unzipper.extract, zip_path, root, password, lambda: job["cancel"])
    os.remove(zip_path)                                   # free the disk before uploading

    ready = []
    for rel, size in files:
        if size == 0:
            skipped.append(f"{rel} (empty file, Telegram can not send it)")
        elif size > SEND_LIMIT:
            skipped.append(f"{rel} (bigger than 2 GB)")
        else:
            ready.append((rel, os.path.join(root, *rel.split("/"))))
    albums = len(ready) > ALBUM_FROM                  # many files: 10 per message is much faster than 1 per message
    step = 10 if albums else 1
    if len(ready) > 3000:
        await bot.send_message(chat_id, f"ℹ️ {len(ready)} files will take a long time: Telegram allows only about one message "
                                        f"per second ({(len(ready) + step - 1) // step} messages). You can /cancel any time.")
    sent = 0
    last = 0.0
    for start in range(0, len(ready), step):
        if job["cancel"]:
            break
        chunk = ready[start:start + step]
        sent += await send_chunk(chat_id, chunk, albums, skipped, status)
        for _, path in chunk:
            try:
                os.remove(path)                           # free the disk as we go
            except OSError:
                pass
        if time.time() - last >= 10:
            last = time.time()
            await safe_edit(status, f"📤 Sending files… {min(start + step, len(ready))}/{len(ready)}\n/cancel to stop.")
        await asyncio.sleep(1.0 if albums else 0.4)

    text = f"✅ Done — {sent} of {len(files)} files sent." if not job["cancel"] else f"🛑 Stopped — {sent} of {len(files)} files sent."
    if skipped:
        text += f"\n\n⚠️ Skipped ({len(skipped)}):\n" + "\n".join(f"• {html.escape(item[:120])}" for item in skipped[:10])
        if len(skipped) > 10:
            text += f"\n… and {len(skipped) - 10} more"
    await show(status, text)


# ------------------------------------------------------------------ /invite
@bot.on_message(filters.private & owner & filters.command("invite"))
async def invite_command(_, message):
    await run_invite(message, message.command[1:])


invite_armed: Dict[int, float] = {}      # owner id -> until when the next plain message is taken as "ID [token]"


async def run_invite(message, args: list) -> None:
    uid = message.from_user.id
    chat_id = invite.normalize_chat_id(args[0]) if args else None
    if chat_id is None:
        invite_armed[uid] = time.time() + 300           # the next message may be just the ID (and token)
        await message.reply_text(
            "Send the channel ID now (just the ID, or the ID and a bot token), "
            "or in one go: <code>/invite -1001234567890</code>\n\n"
            "I make a new invite link through a bot that is an <b>admin</b> of that channel (right: Invite users via link). "
            "By default that is this bot. To use another admin bot of yours, add its token: "
            "<code>/invite -1001234567890 123456:ABC…</code> (I delete your message right away).")
        return
    token = env("BOT_TOKEN")
    other_bot = len(args) > 1
    if other_bot:
        token = args[1]
        if ":" not in token:
            await message.reply_text("❌ That second part does not look like a bot token (it should be like <code>123456:ABC…</code>).")
            return
        try:
            await message.delete()                    # remove the token from the chat
        except Exception:
            pass
    invite_armed.pop(uid, None)
    status = await bot.send_message(message.chat.id, "⏳ Asking Telegram…")
    ok, title, result = await invite.make_link(token, chat_id)
    if ok:
        who = "the bot you gave" if other_bot else "this bot"
        await show(status, f"✅ <b>{html.escape(title or 'Channel')}</b>\nNew invite link (made by {who}):\n{html.escape(result)}\n\n"
                           "Open it from your own account to join. You can revoke it later in the channel's invite links.")
    else:
        await show(status, f"❌ {invite.explain(result)}")


userbot.register(bot, owner, int(env("API_ID")), env("API_HASH"), show, safe_edit)


@bot.on_message(filters.private & owner & filters.command("db"))
async def db_command(_, message):
    detail = message.command[1] if len(message.command) > 1 else None
    await ask_url(message, "db", detail)


async def ask_url(message, mode: str, detail=None) -> None:
    waiting[message.from_user.id] = {"mode": mode, "detail": detail}
    await message.reply_text(
        "🔗 Send the <b>MongoDB URL</b> now (the full <code>mongodb+srv://user:password@…</code> string).\n"
        "I will delete your message right after reading it.  /cancel to stop."
    )


async def reuse_connection(message, mode: str) -> bool:
    """If a connection is already open, use it instead of asking for the URL again."""
    session = get_session(message.from_user.id)
    if session is None:
        return False
    status = await message.reply_text("⏳ Reading the bots…")
    try:
        async with busy:
            databases = await asyncio.wait_for(report.collect(session["client"], LIMIT_MB), timeout=120)
    except Exception:
        close_session(message.from_user.id)
        await show(status, "⚠️ The old connection stopped working. Please send the URL again.")
        return False
    await present(status, session, databases, mode)
    return True


@bot.on_message(filters.private & owner & filters.command("connect_bot"))
async def connect_bot_command(_, message):
    if not await reuse_connection(message, "bots"):
        await ask_url(message, "bots")


@bot.on_message(filters.private & owner & filters.command("premium"))
async def premium_command(_, message):
    if not await reuse_connection(message, "premium"):
        await ask_url(message, "premium")


@bot.on_message(filters.private & owner & filters.text & ~filters.command(["start", "help", "cancel", "db", "done", "connect_bot", "premium", "unzip", "invite", "connect_id", "disconnect_id",
                                                                   "check_bottoken", "check_channel_ids", "check_all_channel_ids", "check_zip"]))
async def receive_text(_, message):
    if invite_armed.get(message.from_user.id, 0) > time.time():     # after a bare /invite: "ID" or "ID token"
        await run_invite(message, (message.text or "").split())
        return
    if userbot.is_waiting(message.from_user.id):      # the session string after /connect_id
        await userbot.on_session_text(message)
        return
    session = get_session(message.from_user.id)
    if session and session.get("wizard"):
        await handle_wizard(message, session)
        return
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
    mode = state.get("mode", "db")
    detail = state.get("detail")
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
            pages = report.render(databases, LIMIT_MB, detail) if mode == "db" else None
        except Exception as exc:
            if client is not None:
                client.close()
            reason = report.redact(f"{type(exc).__name__}: {exc}", uri)[:400]
            await show(status, 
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
    if mode != "db":
        await present(status, sessions[message.from_user.id], databases, mode)
        return
    await show(status, pages[0])
    for page in pages[1:]:
        await bot.send_message(message.chat.id, page)
    await bot.send_message(
        message.chat.id,
        "👇 <b>Open any database to see what is inside it</b> — fields, documents, or a JSON export.\n"
        "<i>The connection stays open for 15 minutes, then closes by itself.</i>",
        reply_markup=db_menu(sessions[message.from_user.id]),
    )


# ------------------------------------------------------------------ bots overview
async def present(status, session, databases, mode: str) -> None:
    """Find the bots stored in the database and show them (/connect_bot) or let the owner pick one (/premium)."""
    session["dbs"] = [d.name for d in databases]
    session["names"] = {d.name: [c.name for c in d.collections] for d in databases}
    session["expires"] = time.time() + SESSION_SECONDS
    session.pop("wizard", None)
    stats: dict = {}
    try:
        bots = await asyncio.wait_for(botscan.scan(session["client"], session["names"], session["dbs"], stats), timeout=120)
    except Exception:
        bots = []
    session["bots"], session["scan_stats"] = bots, stats
    if mode == "premium":
        if bots:
            await show(status, "💎 <b>Premium add</b>\nChoose the bot:", reply_markup=premium_pick_menu(session))
        else:
            await show(status, "💎 <b>Premium add</b>\nI could not find bots in the database, so choose the database:",
                                   reply_markup=premium_db_menu(session))
        return
    if not bots:
        await show(status, 
            "🤖 I could not find any bot token in your databases.\n"
            "Pick the <b>collection where your bots are saved</b> and I will list its documents as bots:",
            reply_markup=collection_picker(session),
        )
        return
    live = None
    try:
        live = await asyncio.wait_for(report.live_connections(session["client"]), timeout=20)
    except Exception:
        pass
    pages = report.render_bots(bots, live, stats)
    await show(status, pages[0])
    for page in pages[1:]:
        await bot.send_message(status.chat.id, page)
    await bot.send_message(status.chat.id, "👇 Tap a bot to <b>add premium</b> for it.", reply_markup=bots_menu(session))


def bots_menu(session) -> Markup:
    rows = [[Button(f"🤖 {botscan.label(b)[:40]}", callback_data=f"pbt:{i}")] for i, b in enumerate(session.get("bots") or [])]
    rows.append([Button("🔎 Some bots are missing — pick another collection", callback_data="bpick")])
    rows.append([Button("📁 Browse databases", callback_data="home")])
    rows.append([Button("✖️ Close connection", callback_data="close")])
    return Markup(rows)


def collection_picker(session) -> Markup:
    rows = []
    for di, db in enumerate(session["dbs"]):
        for ci, coll in enumerate(session["names"][db]):
            rows.append([Button(f"{db} › {coll}"[:45], callback_data=f"bc:{di}:{ci}")])
    rows = rows[:40]
    rows.append([Button("📁 Browse databases", callback_data="home")])
    return Markup(rows)


def premium_pick_menu(session) -> Markup:
    """Bots first; the owner can still choose a database by hand."""
    if not session.get("bots"):
        return premium_db_menu(session)
    rows = [[Button(f"🤖 {botscan.label(b)[:40]}", callback_data=f"pbt:{i}")] for i, b in enumerate(session["bots"])]
    rows.append([Button("📁 Choose database myself", callback_data="pdb")])
    rows.append([Button("⬅️ Back", callback_data="home")])
    return Markup(rows)


def premium_db_menu(session) -> Markup:
    rows = [[Button(f"📁 {name[:40]}", callback_data=f"pb:{i}")] for i, name in enumerate(session["dbs"])]
    rows.append([Button("⬅️ Back", callback_data="home")])
    return Markup(rows)


# ------------------------------------------------------------------ browsing
def db_menu(session) -> Markup:
    rows = [[Button("💎 Premium add", callback_data="pbots")], [Button("⬇️ Download ALL data (one file)", callback_data="xall")]]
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
        [Button("➕ Add", callback_data=f"add:{di}:{ci}"), Button("✏️ Edit", callback_data=f"edit:{di}:{ci}:0"), Button("🗑 Delete", callback_data=f"del:{di}:{ci}:0")],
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
        await show(query.message, "🔒 Connection closed. Send /db to check again.")
        return
    if session is None:
        await query.answer("Session expired. Send /db again.", show_alert=True)
        return
    session["expires"] = time.time() + SESSION_SECONDS
    try:
        if action == "home":
            await show(query.message, "👇 <b>Open any database</b>", reply_markup=db_menu(session))
        elif action == "d":
            di = int(parts[1])
            name = session["dbs"][di]
            await show(query.message, f"📁 <b>{name}</b>\nChoose a collection.", reply_markup=coll_menu(session, di))
        elif action == "c":
            di, ci = int(parts[1]), int(parts[2])
            coll = session["names"][session["dbs"][di]][ci]
            await show(query.message, f"📄 <b>{coll}</b>\nWhat do you want to see?", reply_markup=one_menu(di, ci))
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
        elif action == "add":
            di, ci = int(parts[1]), int(parts[2])
            session["wizard"] = {"mode": "add", "di": di, "ci": ci, "doc": {}, "step": "field"}
            await bot.send_message(
                query.message.chat.id,
                f"➕ <b>Add a document to</b> <code>{session['names'][session['dbs'][di]][ci]}</code>\n\n"
                "Send the <b>field name</b> (for example <code>user_id</code>).\n"
                "You can also paste a whole document as JSON in one message.\n"
                "/done to save · /cancel to stop",
            )
        elif action == "edit":
            di, ci, page = int(parts[1]), int(parts[2]), int(parts[3])
            await show_doc_list(query, session, di, ci, page, "edit")
        elif action == "del":
            di, ci, page = int(parts[1]), int(parts[2]), int(parts[3])
            await show_doc_list(query, session, di, ci, page, "del")
        elif action == "pick":
            di, ci, idx, mode = int(parts[1]), int(parts[2]), int(parts[3]), parts[4]
            await pick_document(query, session, di, ci, idx, mode)
        elif action == "field":
            di, ci, idx, field = int(parts[1]), int(parts[2]), int(parts[3]), parts[4]
            await ask_new_value(query, session, di, ci, idx, field)
        elif action == "delok":
            di, ci, idx = int(parts[1]), int(parts[2]), int(parts[3])
            await do_delete(query, session, di, ci, idx)
        elif action == "pbots":
            await show(query.message, "💎 <b>Premium add</b>\nChoose the bot:", reply_markup=premium_pick_menu(session))
        elif action == "bpick":
            await show(query.message, "Pick the collection that holds more bots. Its documents will be <b>added</b> to the list:",
                                          reply_markup=collection_picker(session))
        elif action == "pdb":
            await show(query.message, "💎 <b>Premium add</b>\nChoose the database:", reply_markup=premium_db_menu(session))
        elif action == "pbt":
            await start_premium_for_bot(query, session, int(parts[1]))
        elif action == "bc":
            di, ci = int(parts[1]), int(parts[2])
            collection, db_name, coll_name = collection_of(session, di, ci)
            await show(query.message, "🔎 Reading that collection…")
            added = await botscan.from_collection(collection, db_name, coll_name)
            current = session.get("bots") or []
            known = {(b["db"], b["coll"], b.get("id") or b["name"]) for b in current}
            session["bots"] = current + [b for b in added if (b["db"], b["coll"], b.get("id") or b["name"]) not in known]
            pages = report.render_bots(session["bots"], None, session.get("scan_stats"))
            await show(query.message, pages[0])
            for page in pages[1:]:
                await bot.send_message(query.message.chat.id, page)
            await bot.send_message(query.message.chat.id, "👇 Tap a bot to <b>add premium</b> for it.", reply_markup=bots_menu(session))
        elif action == "pb":
            await start_premium(query, session, int(parts[1]))
        elif action == "pc":
            await begin_premium(query, session, int(parts[1]), int(parts[2]))
        elif action == "pcn":
            di = int(parts[1])
            names = session["names"][session["dbs"][di]]
            if PREMIUM_COLLECTION not in names:
                names.append(PREMIUM_COLLECTION)
            await begin_premium(query, session, di, names.index(PREMIUM_COLLECTION))
        elif action == "pok":
            await premium_confirm(query, session)
        elif action == "pno":
            session.pop("wizard", None)
            await show(query.message, "✖️ Cancelled. Nothing was saved.", reply_markup=db_menu(session))
    except Exception as exc:
        log.exception("browse failed")
        await bot.send_message(query.message.chat.id, f"❌ <code>{report.redact(type(exc).__name__ + ': ' + str(exc))[:300]}</code>")
    try:
        await query.answer()
    except Exception:
        pass



# ------------------------------------------------------------------ writing (add / edit / delete)
def collection_of(session, di: int, ci: int):
    db_name = session["dbs"][di]
    coll_name = session["names"][db_name][ci]
    return session["client"][db_name][coll_name], db_name, coll_name


async def handle_wizard(message, session) -> None:
    wizard = session["wizard"]
    text = message.text or ""
    if wizard["mode"] == "premium":
        await handle_premium_text(message, session, wizard)
        return
    if wizard["mode"] == "add":
        if not wizard["doc"] and text.strip()[:1] == "{":
            try:
                document = json.loads(text)
                if not isinstance(document, dict):
                    raise ValueError("not an object")
            except Exception:
                await message.reply_text("❌ That is not a valid JSON object. Send the field name instead, or a correct JSON.")
                return
            wizard["doc"] = document
            await finish_add(message, session, wizard)
            return
        if wizard["step"] == "field":
            wizard["field"] = text.strip()
            wizard["step"] = "value"
            await message.reply_text(
                f"Value for <code>{wizard['field']}</code>?\n"
                "<i>Numbers and true/false/null are detected automatically. Wrap in quotes to force text.</i>"
            )
        else:
            wizard["doc"][wizard["field"]] = write_ops.parse_value(text)
            wizard["step"] = "field"
            fields = ", ".join(wizard["doc"].keys())
            await message.reply_text(
                f"✅ Saved <code>{wizard['field']}</code>.\nFields so far: {fields}\n\n"
                "Send the next <b>field name</b>, or /done to save."
            )
    elif wizard["mode"] == "editvalue":
        if wizard.get("await_name"):
            wizard["field"] = text.strip()
            wizard["await_name"] = False
            await message.reply_text(
                f"New value for <code>{wizard['field']}</code>?\n"
                f"<i>Send <code>{write_ops.UNSET}</code> to remove it. Numbers/true/false/null auto-detected; quote to force text.</i>"
            )
            return
        collection, _, _ = collection_of(session, wizard["di"], wizard["ci"])
        _id = wizard["id"]
        field = wizard["field"]
        if text.strip() == write_ops.UNSET:
            changed = await write_ops.unset_field(collection, _id, field)
            note = f"🗑 Field <code>{field}</code> removed." if changed else "No change."
        else:
            value = write_ops.parse_value(text)
            changed = await write_ops.set_field(collection, _id, field, value)
            note = f"✅ <code>{field}</code> updated." if changed else "No change (same value or document gone)."
        session.pop("wizard", None)
        await message.reply_text(note)


# ------------------------------------------------------------------ premium add
async def start_premium_for_bot(query, session, bi: int) -> None:
    """A bot was chosen: look for premium collections, preferring ones named after that bot."""
    bots = session.get("bots") or []
    if bi >= len(bots):
        await query.answer("This list is stale. Send /connect_bot again.", show_alert=True)
        return
    chosen = bots[bi]
    session["premium_bot"] = botscan.label(chosen)
    keys = [k for k in {(chosen.get("username") or "").lower().replace("_bot", "").replace("bot", ""), str(chosen.get("id") or "")} if len(k) >= 3]
    best, other = [], []
    for di, db in enumerate(session["dbs"]):
        for ci, coll in enumerate(session["names"][db]):
            if premium.looks_premium(coll) or premium.looks_premium(db):
                (best if any(k in f"{db} {coll}".lower() for k in keys) else other).append((di, ci))
    candidates = best or other
    if len(candidates) == 1:
        await begin_premium(query, session, *candidates[0])
        return
    rows = [[Button(f"💎 {session['dbs'][di]} › {session['names'][session['dbs'][di]][ci]}"[:45], callback_data=f"pc:{di}:{ci}")]
            for di, ci in candidates[:30]]
    rows.append([Button("📁 Choose database myself", callback_data="pdb")])
    rows.append([Button("⬅️ Back", callback_data="pbots")])
    note = "Which collection stores its premium users?" if candidates else "I found no premium collection. Choose the database yourself."
    await show(query.message, f"🤖 <b>{html.escape(botscan.label(chosen))}</b>\n{note}", reply_markup=Markup(rows))


async def start_premium(query, session, di: int) -> None:
    """A database was chosen: find its premium collection (or let the owner pick one)."""
    session.pop("premium_bot", None)
    db_name = session["dbs"][di]
    names = session["names"][db_name]
    matches = [ci for ci, c in enumerate(names) if premium.looks_premium(c)]
    if len(matches) == 1:
        await begin_premium(query, session, di, matches[0])
        return
    order = matches + [ci for ci in range(len(names)) if ci not in matches]
    rows = [[Button(("💎 " if ci in matches else "📄 ") + names[ci][:40], callback_data=f"pc:{di}:{ci}")] for ci in order[:30]]
    if PREMIUM_COLLECTION not in names:
        rows.append([Button(f"➕ New collection: {PREMIUM_COLLECTION}", callback_data=f"pcn:{di}")])
    rows.append([Button("⬅️ Back", callback_data="pbots")])
    await show(query.message, 
        f"🤖 <b>{html.escape(db_name)}</b>\nWhich collection stores the premium users?", reply_markup=Markup(rows))


async def begin_premium(query, session, di: int, ci: int) -> None:
    collection, db_name, coll_name = collection_of(session, di, ci)
    info = await premium.inspect(collection)
    bot_name = session.pop("premium_bot", None)
    session["wizard"] = {"mode": "premium", "di": di, "ci": ci, "step": "uid", "info": info, "bot": bot_name}
    who = f"🤖 Bot: <b>{html.escape(bot_name)}</b>\n" if bot_name else ""
    await bot.send_message(
        query.message.chat.id,
        f"💎 <b>Premium add</b>\n{who}📁 Database: <code>{html.escape(db_name)}</code>\n📄 Collection: <code>{html.escape(coll_name)}</code>\n\n"
        f"{premium.describe(info)}\n\n"
        "1️⃣ Send the <b>user ID</b>.\n"
        "<i>Tip: send both in one message, like</i> <code>123456789 30</code> <i>(user ID, days)</i>\n"
        "/cancel to stop.",
    )


async def handle_premium_text(message, session, wizard) -> None:
    tokens = (message.text or "").split()
    if wizard["step"] == "confirm":
        await message.reply_text("Press ✅ Confirm or ✖️ Cancel on the message above.")
        return
    if wizard["step"] == "uid":
        if not tokens or not tokens[0].isdigit():
            await message.reply_text("❌ The user ID must be a number. Send it again.")
            return
        wizard["uid"] = int(tokens[0])
        tokens = tokens[1:]
        if not tokens:
            wizard["step"] = "days"
            await message.reply_text("2️⃣ For how many <b>days</b>? (for example <code>30</code>)")
            return
    if not tokens or not tokens[0].isdigit() or not 0 < int(tokens[0]) <= premium.MAX_DAYS:
        wizard["step"] = "days"
        await message.reply_text(f"❌ Days must be a number from 1 to {premium.MAX_DAYS}. Send the days again.")
        return
    days = int(tokens[0])
    collection, db_name, coll_name = collection_of(session, wizard["di"], wizard["ci"])
    try:
        existing, uid_value = await premium.find_existing(collection, wizard["info"], wizard["uid"])
    except Exception as exc:
        await message.reply_text(f"❌ <code>{report.redact(str(exc))[:200]}</code>")
        return
    change = premium.plan(wizard["info"], uid_value, days, existing)
    wizard["plan"], wizard["step"] = change, "confirm"
    if change["mode"] == "extend":
        state = f"🔁 <b>Already premium</b> — the expiry will be extended.\nCurrent expiry: {premium.fmt_expiry(change['old_expiry'])}"
    else:
        state = "🆕 <b>New premium user</b> — a new document will be added."
    rows = [[Button("✅ Confirm", callback_data="pok"), Button("✖️ Cancel", callback_data="pno")]]
    await message.reply_text(
        f"💎 <b>Please check</b>\n{('🤖 Bot: <b>' + html.escape(wizard['bot']) + '</b>' + chr(10)) if wizard.get('bot') else ''}📁 Database: <code>{html.escape(db_name)}</code>\n📄 Collection: <code>{html.escape(coll_name)}</code>\n"
        f"👤 User ID: <code>{wizard['uid']}</code>\n📅 Days: <b>{days}</b>\n⏳ New expiry: <b>{premium.fmt_expiry(change['expiry'])}</b>\n\n"
        f"{state}\n\n<pre>{html.escape(premium.preview_text(change))[:1500]}</pre>",
        reply_markup=Markup(rows),
    )


async def premium_confirm(query, session) -> None:
    wizard = session.get("wizard")
    if not wizard or wizard.get("mode") != "premium" or wizard.get("step") != "confirm":
        await query.answer("Nothing to confirm. Start again with Premium add.", show_alert=True)
        return
    di, ci, change = wizard["di"], wizard["ci"], wizard["plan"]
    collection, db_name, coll_name = collection_of(session, di, ci)
    session.pop("wizard", None)                      # a second tap on Confirm must not write twice
    try:
        await premium.apply(collection, change)
    except Exception as exc:
        await bot.send_message(query.message.chat.id, f"❌ Could not save: <code>{report.redact(str(exc))[:200]}</code>")
        return
    rows = [[Button("💎 Add another", callback_data="pbots")], [Button("⬅️ Back", callback_data="home")]]
    verb = "extended" if change["mode"] == "extend" else "added"
    await show(query.message, 
        f"✅ <b>Premium {verb}</b>\n{('🤖 <b>' + html.escape(wizard['bot']) + '</b> · ') if wizard.get('bot') else ''}📁 <code>{html.escape(db_name)}</code> · 📄 <code>{html.escape(coll_name)}</code>\n"
        f"👤 <code>{wizard['uid']}</code> · ⏳ until <b>{premium.fmt_expiry(change['expiry'])}</b>",
        reply_markup=Markup(rows),
    )


async def finish_add(message, session, wizard) -> None:
    if not wizard["doc"]:
        await message.reply_text("Nothing to save yet. Send at least one field, or /cancel.")
        return
    collection, db_name, coll_name = collection_of(session, wizard["di"], wizard["ci"])
    try:
        new_id = await write_ops.insert_document(collection, wizard["doc"])
    except Exception as exc:
        await message.reply_text(f"❌ Could not add: <code>{report.redact(str(exc))[:200]}</code>")
        return
    session.pop("wizard", None)
    if coll_name not in session["names"][db_name]:
        session["names"][db_name].append(coll_name)
    await message.reply_text(
        f"✅ <b>Added to</b> <code>{coll_name}</code>\n_id = <code>{write_ops.preview(new_id, 40)}</code>",
        reply_markup=one_menu(wizard["di"], wizard["ci"]),
    )


async def show_doc_list(query, session, di, ci, page, mode) -> None:
    collection, _, coll_name = collection_of(session, di, ci)
    labels, ids, has_next = await write_ops.page_of_ids(collection, page)
    session["picked"] = {"di": di, "ci": ci, "ids": ids}
    if not ids:
        await show(query.message, f"<code>{coll_name}</code> has no documents here.", reply_markup=one_menu(di, ci))
        return
    verb = "edit" if mode == "edit" else "delete"
    rows = [[Button(f"{i + 1}. {label}", callback_data=f"pick:{di}:{ci}:{i}:{mode}")] for i, label in enumerate(labels)]
    nav = []
    if page > 0:
        nav.append(Button("◀️", callback_data=f"{mode}:{di}:{ci}:{page - 1}"))
    if has_next:
        nav.append(Button("▶️", callback_data=f"{mode}:{di}:{ci}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([Button("⬅️ Back", callback_data=f"c:{di}:{ci}")])
    await show(query.message, f"Choose a document to <b>{verb}</b> in <code>{coll_name}</code>:", reply_markup=Markup(rows))


async def pick_document(query, session, di, ci, idx, mode) -> None:
    picked = session.get("picked") or {}
    ids = picked.get("ids") or []
    if idx >= len(ids):
        await query.answer("This list is stale. Open Edit/Delete again.", show_alert=True)
        return
    _id = ids[idx]
    collection, _, coll_name = collection_of(session, di, ci)
    doc = await collection.find_one({"_id": _id})
    if doc is None:
        await query.answer("That document is gone.", show_alert=True)
        return
    if mode == "del":
        rows = [[Button("🗑 Yes, delete", callback_data=f"delok:{di}:{ci}:{idx}"), Button("⬅️ No", callback_data=f"c:{di}:{ci}")]]
        await show(query.message, 
            f"Delete this document from <code>{coll_name}</code>?\n\n<pre>{explore.doc_text(doc)[:1500]}</pre>",
            reply_markup=Markup(rows),
        )
    else:
        rows = [[Button(f"{write_ops.preview(k, 20)}", callback_data=f"field:{di}:{ci}:{idx}:{k}")]
                for k in list(doc.keys())[:20] if k != "_id"]
        rows.append([Button("➕ New field", callback_data=f"field:{di}:{ci}:{idx}:")])
        rows.append([Button("⬅️ Back", callback_data=f"edit:{di}:{ci}:0")])
        await show(query.message, 
            f"<pre>{explore.doc_text(doc)[:1200]}</pre>\n\nWhich <b>field</b> do you want to change or add?",
            reply_markup=Markup(rows),
        )


async def ask_new_value(query, session, di, ci, idx, field) -> None:
    picked = session.get("picked") or {}
    ids = picked.get("ids") or []
    if idx >= len(ids):
        await query.answer("This list is stale. Open Edit again.", show_alert=True)
        return
    if not field:
        session["wizard"] = {"mode": "editvalue", "di": di, "ci": ci, "id": ids[idx], "field": None, "await_name": True}
        await bot.send_message(query.message.chat.id, "Send the <b>new field name</b>, then its value in the next message. /cancel to stop.")
        return
    session["wizard"] = {"mode": "editvalue", "di": di, "ci": ci, "id": ids[idx], "field": field}
    await bot.send_message(
        query.message.chat.id,
        f"New value for <code>{field}</code>?\n"
        f"<i>Send <code>{write_ops.UNSET}</code> to remove this field. Numbers/true/false/null auto-detected; quote to force text.</i>",
    )


async def do_delete(query, session, di, ci, idx) -> None:
    picked = session.get("picked") or {}
    ids = picked.get("ids") or []
    if idx >= len(ids):
        await query.answer("Stale list.", show_alert=True)
        return
    collection, _, coll_name = collection_of(session, di, ci)
    try:
        count = await write_ops.delete_document(collection, ids[idx])
    except Exception as exc:
        await bot.send_message(query.message.chat.id, f"❌ <code>{report.redact(str(exc))[:200]}</code>")
        return
    await show(query.message, 
        ("🗑 Deleted." if count else "Nothing deleted (already gone)."),
        reply_markup=one_menu(di, ci),
    )


async def send_full_export(query, session) -> None:
    """Every database and collection the connection can see, split into one or more JSON files."""
    names_by_db = {name: session["names"][name] for name in session["dbs"]}
    total = sum(len(v) for v in names_by_db.values())
    status = await bot.send_message(query.message.chat.id, f"⏳ Exporting everything ({total} collections)… large data is split into parts.")
    workdir = tempfile.mkdtemp(prefix="dbcheck_")
    try:
        paths, count, parts = await explore.export_everything(session["client"], names_by_db, workdir)
        await show(status, f"✅ {count:,} documents from {len(names_by_db)} database(s) in {parts} file(s). Uploading…")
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
