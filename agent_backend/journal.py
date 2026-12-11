"""Single-writer business journal and event deduplication for CU and Gateway."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any


# Missing, null and empty result objects all represent pending work.
_PENDING_REQUEST = "kind='request' AND COALESCE(json_extract(value, '$.result'), '{}') = '{}'"


class Journal:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lockfile = path.with_suffix(path.suffix + ".lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.lockfile.seek(0)
                if not self.lockfile.read(1):
                    self.lockfile.write(b"0")
                    self.lockfile.flush()
                self.lockfile.seek(0)
                msvcrt.locking(self.lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lockfile.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lockfile.close()
            raise RuntimeError("state directory already has an active writer") from None
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;
            CREATE TABLE IF NOT EXISTS records (
                kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY(kind,key));
            CREATE TABLE IF NOT EXISTS inbox (
                peer TEXT NOT NULL, event_id TEXT NOT NULL, PRIMARY KEY(peer,event_id));
        """)
        self.db.execute(f"CREATE INDEX IF NOT EXISTS pending_requests ON records(kind) WHERE {_PENDING_REQUEST}")

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, kind: str, key: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT value FROM records WHERE kind=? AND key=?",
                              (kind, key)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind: str, key: str, value: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?)",
                        (kind, key, json.dumps(value, ensure_ascii=False)))

    def mark_admitted(self, request_id: str) -> bool:
        """Apply the admission reply only while the request is still pending."""
        row = self.get("request", request_id)
        if row is None or row.get("result"):
            return False
        if not row.get("admitted"):
            self.put("request", request_id, {**row, "admitted": True, "status": "accepted"})
        return True

    def records(self, kind: str) -> list[dict]:
        return [json.loads(row[0]) for row in self.db.execute(
            "SELECT value FROM records WHERE kind=? ORDER BY rowid", (kind,))]

    def pending_requests(self) -> list[dict]:
        return [json.loads(row[0]) for row in self.db.execute(
            f"SELECT value FROM records WHERE {_PENDING_REQUEST} ORDER BY rowid")]

    def pending_request_count(self) -> int:
        return self.db.execute(f"SELECT COUNT(*) FROM records WHERE {_PENDING_REQUEST}").fetchone()[0]

    def delete(self, kind: str, key: str) -> None:
        self.db.execute("DELETE FROM records WHERE kind=? AND key=?", (kind, key))

    def seen(self, peer: str, event_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM inbox WHERE peer=? AND event_id=?",
                               (peer, event_id)).fetchone() is not None

    def accept(self, peer: str, event_id: str) -> bool:
        """Return True when this transaction first records the event."""
        inserted = self.db.execute("INSERT OR IGNORE INTO inbox VALUES (?,?)", (peer, event_id))
        return inserted.rowcount == 1

    def close(self) -> None:
        self.db.close()
        self.lockfile.close()
