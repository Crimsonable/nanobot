import pytest

from agent_backend.journal import Journal
from container_up.journal import ControlJournal


def test_bucket_queries_search_by_bucket_including_ordered_readback(tmp_path):
    db = ControlJournal(tmp_path / "control.sqlite")
    try:
        queries = []
        db.db.set_trace_callback(queries.append)
        db.bucket_has_pending("a")
        db.bucket_has_pending("a", awaiting_admission_only=True)
        db.pending_in_bucket("a")
        db.pending_in_bucket("a", admitted_only=True)
        db.db.set_trace_callback(None)
        assert len(queries) == 4
        for sql in queries:
            plan = [r[3] for r in db.db.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any("SEARCH" in step and "pending_by_bucket" in step for step in plan), plan
    finally:
        db.close()


def test_bucket_queries_upgrade_existing_rows_and_track_recovery(tmp_path):
    path = tmp_path / "control.sqlite"
    legacy = Journal(path)
    for rid, extra in (
        ("new", {}), ("accepted", {"admitted": True, "result": None}),
        ("queued", {"admitted": False, "result": {}}), ("old", {"admitted": None}),
        ("done", {"admitted": True, "result": {"status": "completed"}}),
        ("other", {"bucket_id": "b", "admitted": True}),
    ):
        legacy.put("request", rid, {"request_id": rid, "bucket_id": "a", **extra})
    legacy.put("binding", "ignored", {"bucket_id": "a"})
    legacy.close()

    db = ControlJournal(path)
    try:
        assert [r["request_id"] for r in db.pending_in_bucket("a")] == ["new", "accepted", "queued", "old"]
        assert [r["request_id"] for r in db.pending_in_bucket("a", admitted_only=True)] == ["accepted"]
        assert db.bucket_has_pending("a", awaiting_admission_only=True)
        assert db.bucket_has_pending("b") and not db.bucket_has_pending("b", awaiting_admission_only=True)
        assert not db.bucket_has_pending("empty")
        with pytest.raises(RuntimeError, match="rollback"):
            with db.transaction():
                db.put("request", "other", {"bucket_id": "b", "result": {"status": "failed"}})
                assert not db.bucket_has_pending("b")
                raise RuntimeError("rollback")
        assert db.mark_admitted("new")
        db.delete("request", "queued")
        db.delete("request", "old")
    finally:
        db.close()
    db = ControlJournal(path)
    try:
        assert {r["request_id"] for r in db.pending_requests()} == {"new", "accepted", "other"}
        assert db.bucket_has_pending("a") and not db.bucket_has_pending("a", awaiting_admission_only=True)
    finally:
        db.close()
