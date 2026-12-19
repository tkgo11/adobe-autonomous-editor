"""Atomic text publication for known job output paths."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile


def write_text_atomically(path: Path, content: str) -> None:
    """Publish UTF-8 without opening an existing output as a write target."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Refusing to replace redirected or nonregular output: {path.name}")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
        member = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(member, path)
        finally:
            handle.close()
            member.unlink(missing_ok=True)


def open_job_log(path: Path):
    """Append only to a regular local log without following a symbolic link."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Refusing redirected job log: {path.name}")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Job log must be a standalone regular file: {path.name}")
        return os.fdopen(descriptor, mode="a", encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        raise
