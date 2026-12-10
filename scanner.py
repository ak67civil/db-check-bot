"""Finds Telegram bot tokens and channel/supergroup IDs inside a file or a zip of code.

Pattern matching only: nothing here contacts Telegram, and a match is not proof the token
still works or that the ID is really a channel. Used by /check_bottoken, /check_channel_ids
and /check_zip.
"""
from __future__ import annotations

import os
import zipfile
from re import compile as _re
from typing import List, Tuple

TOKEN_RE = _re(r"(?<![0-9A-Za-z])(\d{6,12}:[A-Za-z0-9_-]{30,45})(?![A-Za-z0-9_-])")
CHANNEL_RE = _re(r"(?<![0-9])(-100\d{6,13})(?![0-9])")

MAX_ZIP_FILES = 6000
MAX_ZIP_TOTAL = 300 * 1024 * 1024     # stop reading a zip's content after this much decompressed data
MAX_ENTRY_BYTES = 25 * 1024 * 1024    # a single file bigger than this (declared size) is skipped, not read
PER_FILE_READ = 2 * 1024 * 1024       # only the first part of a very long file is scanned


def read_text(data: bytes) -> str:
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="ignore")


def _dedup(matches) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for value in matches:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def find_tokens(text: str) -> List[str]:
    return _dedup(m.group(1) for m in TOKEN_RE.finditer(text))


def find_channel_ids(text: str) -> List[str]:
    return _dedup(m.group(1) for m in CHANNEL_RE.finditer(text))


def mask(token: str) -> str:
    head, _, tail = token.partition(":")
    return f"{head}:{tail[:4]}…{tail[-4:]}" if len(tail) > 8 else token


def scan_zip(path: str) -> Tuple[List[str], List[str], int, int]:
    """(tokens, channel ids, files scanned, files skipped-too-big) found anywhere in a zip's files."""
    tokens: List[str] = []
    channels: List[str] = []
    seen_t: set = set()
    seen_c: set = set()
    scanned = skipped = 0
    total = 0
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if scanned >= MAX_ZIP_FILES or total >= MAX_ZIP_TOTAL:
                break
            if info.file_size > MAX_ENTRY_BYTES:
                skipped += 1
                continue
            try:
                with zf.open(info) as fh:
                    data = fh.read(PER_FILE_READ)
            except Exception:
                skipped += 1
                continue
            scanned += 1
            total += len(data)
            text = read_text(data)
            for token in find_tokens(text):
                if token not in seen_t:
                    seen_t.add(token)
                    tokens.append(token)
            for cid in find_channel_ids(text):
                if cid not in seen_c:
                    seen_c.add(cid)
                    channels.append(cid)
    return tokens, channels, scanned, skipped


def report(tokens: List[str], channels: List[str], note: str = "") -> str:
    lines = [note] if note else []
    lines.append(f"🤖 Bot tokens found: {len(tokens)}")
    lines += [f"{i}. {t}" for i, t in enumerate(tokens, 1)] or ["(none)"]
    lines.append("")
    lines.append(f"📣 Channel / supergroup IDs found: {len(channels)}")
    lines += [f"{i}. {c}" for i, c in enumerate(channels, 1)] or ["(none)"]
    lines.append("")
    lines.append("⚠️ This file has live bot tokens in it. Do not share it; delete it once you have copied what you need.")
    return "\n".join(lines)
