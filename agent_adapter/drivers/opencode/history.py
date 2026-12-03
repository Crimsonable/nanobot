"""Verify native transcript readback inside the OpenCode driver."""
from pathlib import Path


def verify_history(expected: dict, actual: dict) -> None:
    # Native import regenerates slug, project and bookkeeping timestamps.
    fields = ("id", "parentID", "title", "agent", "model", "metadata", "permissions")
    if (any(expected["info"].get(key) != actual["info"].get(key) for key in fields)
            or Path(expected["info"]["location"]["directory"]).resolve()
            != Path(actual["info"]["location"]["directory"]).resolve()
            or expected["messages"] != actual["messages"]):
        raise RuntimeError("native import history readback mismatch")
