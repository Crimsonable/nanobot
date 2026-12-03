"""Read execution completion independently of Gateway delivery or receipt."""
from agent_backend.models import ExecutionStatus
from agent_backend.native_sse import messages


async def execution_status(client, row):
    native = row["native"]
    history = await messages(client.http, native["session_id"], message_id=native["message_id"])
    if not history:
        return None
    boundary = next((i for i, m in enumerate(history[1:], 1) if m["type"] == "user"), len(history))
    has_next = boundary < len(history)
    history = history[:boundary]
    if not has_next:
        if history[-1]["type"] != "idle" or not await client.idle(await client.tree(native["session_id"])):
            return None
    outcome = history[-1] if history[-1]["type"] == "idle" else None
    if outcome is None:
        last = next((m for m in reversed(history) if m["type"] == "assistant"), {})
        error = last.get("error")
        outcome = {"outcome": "failed" if error else "succeeded", "error": error}
    error = outcome.get("error")
    return ExecutionStatus(request_id=row["request_id"],
        status={"succeeded": "completed", "failed": "failed", "interrupted": "cancelled"}[outcome["outcome"]],
        error=error.get("message", str(error)) if isinstance(error, dict) else error)
