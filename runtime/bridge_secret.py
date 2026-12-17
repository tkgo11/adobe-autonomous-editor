"""Private, link-checked storage for the local bridge credential."""
from __future__ import annotations

import os
import secrets
import stat
import tempfile
from pathlib import Path


def _check_target(path):
    # Resolve the existing parent before opening any file and reject redirects.
    if path.parent != path.parent.resolve(strict=True):
        raise ValueError("Bridge credential directory must not traverse a link")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Bridge credential must be a regular file")


def _read_secret(path):
    _check_target(path)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, encoding="ascii") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Bridge credential must be a standalone regular file")
        if hasattr(os, "getuid"):
            if info.st_uid != os.getuid():
                raise ValueError("Bridge credential must belong to the current user")
            os.fchmod(handle.fileno(), 0o600)
        value = handle.read(513).strip()
    if not 32 <= len(value) <= 512 or not value.isascii() or any(char.isspace() for char in value):
        raise ValueError("Invalid stored bridge credential")
    return value


def _stage_secret(path, secret):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="ascii", delete=False) as handle:
        member = Path(handle.name)
        try:
            handle.write(secret)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            member.unlink(missing_ok=True)
            raise
    return member


def prepare_secret(path: Path) -> str:
    path = path.absolute()
    try:
        return _read_secret(path)
    except FileNotFoundError:
        pass
    pending = _stage_secret(path, secrets.token_urlsafe(32))
    try:
        try:
            # The completed file appears atomically and competing jobs preserve
            # the credential already selected by the winner.
            os.link(pending, path)
        except FileExistsError:
            pass
    finally:
        pending.unlink()
    return _read_secret(path)


def save_secret(path: Path, secret: str) -> None:
    path = path.absolute()
    _check_target(path)
    pending = _stage_secret(path, secret)
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
