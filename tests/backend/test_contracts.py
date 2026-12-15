import sqlite3

import pytest
from pydantic import ValidationError

from agent_backend.journal import Journal
from agent_backend.models import Attachment, Identity


def test_identity_and_filename_boundaries():
    assert (
        Identity(frontend_id="a/b", user_id="c").identity_id
        != Identity(frontend_id="a-b", user_id="c").identity_id
    )
    for name in ["../x", "a/b", "a\\b", "..", "bad\n.txt"]:
        with pytest.raises(ValidationError):
            Attachment(filename=name)
    with pytest.raises(ValidationError):
        Identity(frontend_id="f", user_id="u", admin=True)


def test_journal_transactions_survive_restart_without_a_transport_outbox(tmp_path):
    db = Journal(tmp_path / "state.db")
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.put("request", "r", {"status": "completed"})
            assert db.accept("native", "event")
            raise RuntimeError("crash")
    assert db.get("request", "r") is None and not db.seen("native", "event")
    with db.transaction():
        db.put("request", "r", {"status": "completed"})
        assert db.accept("native", "event")
        assert not db.accept("native", "event")
    with pytest.raises(RuntimeError, match="active writer"):
        Journal(tmp_path / "state.db")
    db.close()
    db = Journal(tmp_path / "state.db")
    assert db.get("request", "r")["status"] == "completed" and db.seen("native", "event")
    assert not db.db.execute("SELECT 1 FROM sqlite_master WHERE name='outbox'").fetchone()
    db.close()


def test_pending_requests_index_includes_existing_rows_and_tracks_transactions(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as legacy:
        legacy.execute("CREATE TABLE records (kind TEXT, key TEXT, value TEXT, PRIMARY KEY(kind,key))")
        legacy.executemany("INSERT INTO records VALUES (?,?,?)", [
            ("request", "old", '{"request_id":"old"}'),
            ("request", "done", '{"result":{"status":"completed"}}'),
            ("request", "null", '{"request_id":"null","result":null}'),
            ("request", "empty", '{"request_id":"empty","result":{}}'),
            ("binding", "other", '{}'),
        ])
    legacy.close()
    db = Journal(path)
    try:
        assert [row["request_id"] for row in db.pending_requests()] == ["old", "null", "empty"]
        with pytest.raises(RuntimeError):
            with db.transaction():
                db.put("request", "old", {"result": {"status": "failed"}})
                assert db.pending_request_count() == 2
                raise RuntimeError("rollback")
        assert db.pending_request_count() == 3
        db.put("request", "empty", {"result": {"status": "cancelled"}})
        db.delete("request", "null")
        assert db.pending_requests() == [{"request_id": "old"}]
        assert db.pending_request_count() == 1
    finally:
        db.close()
