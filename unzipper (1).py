"""Safe zip reading for the /unzip command.

Files are extracted one by one to disk (never loaded into memory), every path is checked so an
entry like ../../x can not escape the work folder, and junk such as __MACOSX is skipped.
"""
from __future__ import annotations

import os
import shutil
import zipfile
import zlib
from typing import Callable, List, Optional, Tuple

MAX_FILES = int(os.environ.get("UNZIP_MAX_FILES", "200000"))
JUNK_DIRS = ("__macosx/",)
JUNK_FILES = (".ds_store", "thumbs.db")


class ZipProblem(Exception):
    """A problem the owner can understand (message is shown as it is)."""


def fix_name(info: zipfile.ZipInfo) -> str:
    """Zips made on Windows often store UTF-8 names without the UTF-8 flag; undo the wrong cp437 decoding."""
    name = info.filename
    if not (info.flag_bits & 0x800):
        try:
            name = name.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def is_junk(name: str) -> bool:
    low = name.replace("\\", "/").lower()
    return low.startswith(JUNK_DIRS) or low.rsplit("/", 1)[-1] in JUNK_FILES


def safe_target(dest: str, name: str) -> Optional[Tuple[str, str]]:
    """(clean relative path, full path inside dest) or None when the name is unsafe."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or ":" in parts[0]:
        return None
    target = os.path.abspath(os.path.join(dest, *parts))
    if os.path.commonpath([dest, target]) != dest:
        return None
    return "/".join(parts), target


def open_zip(path: str, password: Optional[str]) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ZipProblem("This is not a valid zip file, or it is damaged.")
    if password:
        zf.setpassword(password.encode("utf-8"))
    return zf


def inspect(path: str, password: Optional[str]) -> Tuple[int, int]:
    """(number of files, total size after extraction), junk not counted."""
    with open_zip(path, password) as zf:
        files = [i for i in zf.infolist() if not i.is_dir() and not is_junk(fix_name(i))]
        return len(files), sum(i.file_size for i in files)


def extract(path: str, dest: str, password: Optional[str], cancelled: Callable[[], bool]) -> Tuple[List[Tuple[str, int]], List[str]]:
    """Extract everything into dest. Returns ([(relative path, size)], [skipped notes])."""
    dest = os.path.abspath(dest)
    os.makedirs(dest, exist_ok=True)
    done: List[Tuple[str, int]] = []
    skipped: List[str] = []
    with open_zip(path, password) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = fix_name(info)
            if is_junk(name):
                continue
            if cancelled():
                raise ZipProblem("Cancelled.")
            safe = safe_target(dest, name)
            if safe is None:
                skipped.append(f"{name} (unsafe path)")
                continue
            rel, target = safe
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
            except RuntimeError as exc:
                if "password" in str(exc).lower() or "encrypted" in str(exc).lower():
                    raise ZipProblem("This zip needs a password, or the password is wrong.\nUse: /unzip yourpassword")
                raise ZipProblem(f"Could not read {rel}.")
            except NotImplementedError:
                raise ZipProblem("This zip uses AES encryption or an unsupported compression, which I can not open.")
            except (zipfile.BadZipFile, zlib.error, EOFError):
                if password:
                    raise ZipProblem("The password is wrong, or the zip is damaged.")
                skipped.append(f"{rel} (damaged)")
                try:
                    os.remove(target)
                except OSError:
                    pass
                continue
            done.append((rel, os.path.getsize(target)))
    done.sort(key=lambda item: item[0].lower())
    return done, skipped
