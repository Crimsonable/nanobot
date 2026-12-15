"""Cancellation rules shared by the request journals and the attachment endpoints."""
import time

from agent_backend.journal import Journal
from agent_backend.protocol import CancelRequest


def is_cancel_command(content: str) -> bool:
    return content.strip().lower() == "/cancel"


def pending_cancellation(row: dict) -> CancelRequest | None:
    if row.get("cancel_requested"):
        # Older records can contain the intent without a separate timeout flag.
        return CancelRequest(expired=row.get("cancel_expired", False))
    deadline = row["submit"].get("deadline_at")
    if deadline is not None and deadline <= time.time():
        return CancelRequest(expired=True)
    return None


def request_closed(row: dict) -> bool:
    return bool(row.get("result")) or pending_cancellation(row) is not None


def record_cancellation(db: Journal, row: dict, cancel: CancelRequest) -> CancelRequest:
    """Keep the first recorded reason across retries, before contacting the backend."""
    if "cancel_expired" in row:
        cancel = CancelRequest(expired=row["cancel_expired"])
        if row.get("cancel_requested"):
            return cancel
    db.put("request", row["request_id"], {**row, "cancel_requested": True, "cancel_expired": cancel.expired})
    return cancel
