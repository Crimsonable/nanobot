"""CU-only queries on the durable request journal."""
import json
from pathlib import Path

from agent_backend.journal import PENDING_REQUEST, Journal

_BUCKET = "json_extract(value, '$.bucket_id')"
_ADMITTED = "COALESCE(json_extract(value, '$.admitted'), 0)"
_IN_BUCKET = f"{PENDING_REQUEST} AND {_BUCKET} = ?"


class ControlJournal(Journal):
    def __init__(self, path: Path):
        super().__init__(path)
        self.db.execute(f"CREATE INDEX IF NOT EXISTS pending_by_bucket "
                        f"ON records({_BUCKET}, {_ADMITTED}) WHERE {PENDING_REQUEST}")

    def bucket_has_pending(self, bucket_id: str, *, awaiting_admission_only: bool = False) -> bool:
        where = f"{_IN_BUCKET} AND {_ADMITTED} = 0" if awaiting_admission_only else _IN_BUCKET
        return self.db.execute(f"SELECT 1 FROM records WHERE {where} LIMIT 1", (bucket_id,)).fetchone() is not None

    def pending_in_bucket(self, bucket_id: str, *, admitted_only: bool = False) -> list[dict]:
        where = f"{_IN_BUCKET} AND {_ADMITTED} = 1" if admitted_only else _IN_BUCKET
        # Otherwise SQLite can scan every pending row to satisfy ORDER BY without a sort.
        return [json.loads(row[0]) for row in self.db.execute(
            f"SELECT value FROM records INDEXED BY pending_by_bucket WHERE {where} ORDER BY rowid", (bucket_id,))]
