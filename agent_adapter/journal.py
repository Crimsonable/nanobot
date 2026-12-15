"""SQLite storage for one Adapter's request-scoped event log."""
import json
from pathlib import Path

from agent_backend.journal import PENDING_REQUEST, Journal
from agent_backend.protocol import ProtocolError


class AdapterJournal(Journal):
    def __init__(self, path: Path):
        super().__init__(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS adapter_events (
            request_id TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(request_id,seq))""")
        self.db.execute("CREATE INDEX IF NOT EXISTS adapter_events_by_name ON adapter_events(request_id,name,seq)")
        # Preserve existing payloads and replay cursors when upgrading the public event name.
        self.db.execute("UPDATE adapter_events SET name='adapter.event' WHERE name='opencode.event'")

    def session_pending(self, sid: str) -> bool:
        return self.db.execute(
            f"SELECT 1 FROM records WHERE {PENDING_REQUEST} "
            "AND json_extract(value, '$.submit.session_id')=? LIMIT 1", (sid,)
        ).fetchone() is not None

    def awaiting_admission(self) -> bool:
        return self.db.execute(
            f"SELECT 1 FROM records WHERE {PENDING_REQUEST} "
            "AND COALESCE(json_extract(value, '$.admitted'), 0)=0 LIMIT 1"
        ).fetchone() is not None

    def require_request(self, rid: str) -> None:
        if not self.db.execute("SELECT 1 FROM records WHERE kind='request' AND key=?", (rid,)).fetchone():
            raise ProtocolError("REQUEST_NOT_FOUND", "request not found", 404)

    def last_sequence(self, rid: str) -> int:
        return self.db.execute(
            "SELECT COALESCE(MAX(seq),0) FROM adapter_events WHERE request_id=?", (rid,)
        ).fetchone()[0]

    def append_event(self, rid: str, name: str, data: dict) -> int:
        sequence = self.last_sequence(rid) + 1
        self.db.execute("INSERT INTO adapter_events VALUES (?,?,?,?)",
                        (rid, sequence, name, json.dumps(data, ensure_ascii=False)))
        return sequence

    def latest_event_data(self, rid: str, name: str):
        event = self.db.execute(
            "SELECT data FROM adapter_events WHERE request_id=? AND name=? ORDER BY seq DESC LIMIT 1",
            (rid, name)).fetchone()
        return json.loads(event[0]) if event else None

    def event_page(self, rid: str, after: int, limit: int):
        return self.db.execute("""SELECT seq, name, data FROM adapter_events
            WHERE request_id=? AND seq>? ORDER BY seq LIMIT ?""", (rid, after, limit)).fetchall()

    def has_result(self, rid: str) -> bool:
        # The terminal frame and the request result are committed in the same transaction.
        return self.db.execute(
            "SELECT 1 FROM adapter_events WHERE request_id=? AND name='adapter.result' LIMIT 1", (rid,)
        ).fetchone() is not None
