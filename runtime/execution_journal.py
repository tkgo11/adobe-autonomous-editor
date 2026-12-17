"""Crash-safe per-job operation intents and execution reports."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile

from operation_contracts import canonical_json


@contextmanager
def _process_lock(path):
    # The kernel releases the lock on process exit. The file has no ownership
    # information, so a stale filename does not require deletion.
    if path.is_symlink():
        raise RuntimeError("Execution lock must not be a symbolic link")
    with path.open("a+b") as lock:
        if os.fstat(lock.fileno()).st_size == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Another process holds this job's execution lock") from exc
        yield


def _digest(document):
    return hashlib.sha256(canonical_json(document).encode("utf-8")).hexdigest()


def operation_records(actions, plan_path, policy):
    source_id = _digest(str(plan_path.resolve()))
    return [
        (
            f"explicit:{action['idempotencyKey']}" if "idempotencyKey" in action else f"{source_id}:{index}",
            _digest({"policy": policy, "action": action}),
        )
        for index, action in enumerate(actions)
    ]


class Journal:
    def __init__(self, database):
        self.database = database

    @classmethod
    @contextmanager
    def open(cls, job):
        directory = job / "runtime"
        if directory.is_symlink():
            raise RuntimeError("Execution journal directory must not be a symbolic link")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "execution-journal.sqlite3"
        if path.is_symlink():
            raise RuntimeError("Execution journal must not be a symbolic link")
        with _process_lock(directory / "execution.lock"):
            if not path.exists():
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            database = sqlite3.connect(path)
            try:
                database.execute("PRAGMA synchronous = FULL")
                database.execute(
                    "CREATE TABLE IF NOT EXISTS operations ("
                    "operation_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
                    "state TEXT NOT NULL, evidence TEXT)"
                )
                database.execute("CREATE TABLE IF NOT EXISTS verified_reports (report_digest TEXT PRIMARY KEY)")
                yield cls(database)
            finally:
                database.close()

    def record_verified_report(self, report):
        with self.database:
            self.database.execute("INSERT OR IGNORE INTO verified_reports VALUES (?)", (_digest(report),))

    def has_verified_report(self, report):
        return self.database.execute(
            "SELECT 1 FROM verified_reports WHERE report_digest = ?", (_digest(report),)
        ).fetchone() is not None

    def validate_keys(self, operations):
        for key, fingerprint in operations:
            row = self.lookup(key)
            if row and row[0] != fingerprint:
                raise RuntimeError(f"Operation {key!r} changed after its intent was recorded")

    def lookup(self, key):
        return self.database.execute(
            "SELECT fingerprint, state, evidence FROM operations WHERE operation_key = ?", (key,)
        ).fetchone()

    def uncertain_operations(self):
        return {
            row[0] for row in self.database.execute(
                "SELECT operation_key FROM operations WHERE state IN ('INTENT', 'UNKNOWN_OUTCOME')"
            )
        }

    def intent(self, key, fingerprint, evidence=None):
        with self.database:
            self.database.execute(
                "INSERT INTO operations VALUES (?, ?, 'INTENT', ?) "
                "ON CONFLICT(operation_key) DO UPDATE SET state='INTENT', evidence=excluded.evidence "
                "WHERE operations.fingerprint=excluded.fingerprint AND operations.state='NOT_DISPATCHED'",
                (key, fingerprint, canonical_json(evidence) if evidence else None),
            )
            if not self.database.execute("SELECT changes()").fetchone()[0]:
                raise RuntimeError(f"Operation {key!r} already has an unresolved intent")

    def result(self, key, state, evidence):
        with self.database:
            updated = self.database.execute(
                "UPDATE operations SET state=?, evidence=? WHERE operation_key=? AND state IN ('INTENT', 'UNKNOWN_OUTCOME')",
                (state, canonical_json(evidence), key),
            )
            if updated.rowcount != 1:
                raise RuntimeError(f"Missing intent for {key!r}")


def atomic_report(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False,
    ) as handle:
        temp = Path(handle.name)
        try:
            handle.write(canonical_json(payload) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
