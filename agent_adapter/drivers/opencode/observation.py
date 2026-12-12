"""Turn boundaries and deterministic projection of one OpenCode observation."""
from copy import deepcopy
from dataclasses import dataclass
from math import inf

from agent_adapter.drivers.base import Observation
from agent_adapter.drivers.opencode.events import SESSION_EVENTS, part_id, session_info, translate
from agent_adapter.drivers.opencode.reply import accumulate, result_for, snapshot_events
from agent_adapter.drivers.opencode.transport import compact_uploads
from agent_backend.models import digest
from agent_backend.protocol import AgentEvent

DELTAS = {"session.text.delta", "session.reasoning.delta"}


@dataclass(frozen=True)
class Turn:
    messages: list[dict]
    start: float
    end: float
    has_next: bool

    @classmethod
    def from_history(cls, history):
        """History begins with the requested input, including any later queued turns."""
        boundary = next((i for i, m in enumerate(history[1:], 1) if m["type"] == "user"), len(history))
        current = history[:boundary]
        start = next((m["time"]["created"] for m in current if m["type"] == "assistant"),
                     current[0]["time"]["created"])
        end = next((m["time"]["created"] for m in history[boundary:] if m["type"] == "assistant"), inf)
        return cls(current, start, end, boundary < len(history))

    def outcome(self):
        if self.messages[-1]["type"] == "idle":
            return self.messages[-1]
        # Native inactivity or a later turn can establish the boundary without an idle marker.
        last = next((m for m in reversed(self.messages) if m["type"] == "assistant"), {})
        error = last.get("error")
        if error:
            interrupted = isinstance(error, dict) and error.get("type") == "aborted"
            return {"outcome": "interrupted" if interrupted else "failed", "error": error}
        if not last or last.get("time", {}).get("completed") is None or last.get("finish") in {None, "tool-calls", "error"}:
            return {"outcome": "failed", "error": "NATIVE_EXECUTION_INTERRUPTED"}
        return {"outcome": "succeeded", "error": None}


def _delta_part(event, projection):
    data = event["data"]
    category = event["type"].split(".")[1]
    pid = part_id(f"{data['assistantMessageID']}:{category}:{data['ordinal']}")
    part = projection.get("parts", {}).get(pid)
    return part if part and part.get("time", {}).get("end") is None else None


def _live_event_in_turn(event, turn, native, assistants, state, sessions):
    data = event.get("data", {})
    sid = data.get("sessionID")
    lifecycle = event["type"] in SESSION_EVENTS
    lower = turn.messages[0]["time"]["created"] if lifecycle else turn.start
    if sid not in sessions or not lower <= event.get("created", 0) < turn.end:
        return False
    if sid == native["session_id"]:
        if data.get("assistantMessageID") and data["assistantMessageID"] not in assistants:
            return False
        if data.get("inboxID") and data["inboxID"] != native["message_id"]:
            return False
    if not lifecycle and event["created"] <= state.get("snapshot_through", {}).get(sid, -1):
        return False
    if event["type"] in DELTAS:
        return _delta_part(event, state["projections"][sid]) is not None
    return True


def _emit(output, sid, event):
    state = output.checkpoint
    frames = translate(event, state["projections"][sid])
    output.events.extend(AgentEvent.model_validate(frame) for frame in frames)
    if (sid == state["native"]["session_id"] and output.first_text_event_id is None
            and event["type"] in {"session.text.delta", "session.text.ended"}):
        text = event["data"].get("delta") or event["data"].get("text")
        if frames and text and not text.isspace():
            output.first_text_event_id = frames[0]["id"]


def track_stream(checkpoint, cursor, turn, timelines):
    """Remember membership even for idle children so their next lifecycle event reconciles."""
    sessions = {}
    for sid, timeline in timelines.items():
        last = timeline[-1] if timeline else None
        active = last and last["type"] == "assistant" and last["time"].get("completed") is None
        sessions[sid] = last["id"] if active else None
    if any(sessions.values()):
        checkpoint["stream"] = {**cursor, "sessions": sessions, "start": turn.start}


def project_deltas(checkpoint, events):
    """Only advance open parts of assistants verified by the last native snapshot."""
    cursor = checkpoint.get("stream")
    if not cursor:
        return None
    tail = events.since(cursor)
    if not tail:
        return None
    # Copy only the parts we change. A failed commit must leave the caller's state
    # and its read position intact so the same events can be projected again.
    projections = checkpoint["projections"].copy()
    state = {**checkpoint, "projections": projections}
    output = Observation(checkpoint=state)
    seen = set(checkpoint["seen"])
    for event in tail:
        data = event.get("data") or {}
        sid = data.get("sessionID")
        if not sid or data.get("parentID") in cursor["sessions"]:
            return None
        if sid not in cursor["sessions"]:
            continue
        if (event["type"] not in DELTAS or not cursor["sessions"][sid]
                or data.get("assistantMessageID") != cursor["sessions"][sid]
                or event["created"] < cursor["start"]
                or event["created"] <= state["snapshot_through"][sid]
                or (data.get("inboxID") and data["inboxID"] != state["native"]["message_id"])):
            return None
        if event["id"] in seen:
            continue
        projection = projections[sid]
        part = _delta_part(event, projection)
        if not part:
            return None
        if projection is checkpoint["projections"][sid]:
            projections[sid] = {**projection, "parts": projection["parts"].copy()}
        projections[sid]["parts"][part["id"]] = part.copy()
        _emit(output, sid, event)
        seen.add(event["id"])
    if not output.events:
        return None
    state["stream"] = {**cursor, "position": events.position}
    state["seen"] = sorted(seen)
    return output


def project_observation(request_id, checkpoint, turn, tree, timelines, live_events, *, settled):
    """Return public frames and native events eligible for logging. Inputs are read-only."""
    state = deepcopy(checkpoint)
    native = state["native"]
    root = native["session_id"]
    output = Observation(checkpoint=state)
    seen = set(state.get("seen", []))
    projections = state.setdefault("projections", {})
    # Old checkpoints can still carry inline uploads in their private tool state.
    for projection in projections.values():
        for part in projection.get("parts", {}).values():
            if part.get("type") == "tool":
                compact_uploads(part["state"])
    for info in tree:
        # Creation can predate the live connection. Seed lifecycle projection from the resource.
        projections.setdefault(info["id"], {}).setdefault("session", session_info(info))

    accepted = []

    def ingest(sid, event):
        if event["id"] in seen:
            return
        projections[sid]["directory"] = tree[0]["location"]["directory"]
        _emit(output, sid, event)
        seen.add(event["id"])
        accepted.append(event)

    assistants = {m["id"] for m in turn.messages if m["type"] == "assistant"}
    for event in live_events:
        if _live_event_in_turn(event, turn, native, assistants, state, timelines):
            ingest(event["data"]["sessionID"], event)

    reply = {}
    for sid, timeline in timelines.items():
        for event in snapshot_events(sid, timeline):
            if settled and sid == root:
                accumulate(reply, event)
            ingest(sid, event)
        through = max((m["time"].get("completed", m["time"]["created"] if m["type"] == "idle" else -1)
                       for m in timeline), default=-1)
        state.setdefault("snapshot_through", {})[sid] = through

    for info in tree:
        value = session_info(info)
        projected = projections[info["id"]]["session"]
        if projected["time"]["updated"] > value["time"]["updated"]:
            value = deepcopy(projected)
        key = "snapshot_session_" + digest(value)
        if key not in seen:
            output.events.append(AgentEvent(id=key, type="session.updated", properties={"info": value}))
            seen.add(key)
        projections[info["id"]]["session"] = value
    state["seen"] = sorted(seen)

    if settled:
        outcome = turn.outcome()
        if turn.messages[-1]["type"] != "idle":
            reply["execution"] = "session.execution." + outcome["outcome"]
        error = outcome.get("error")
        terminal = {"request_id": request_id,
                    "status": {"succeeded": "completed", "failed": "failed", "interrupted": "cancelled"}[outcome["outcome"]],
                    "error": error.get("message", str(error)) if isinstance(error, dict) else error}
        output.result = result_for(terminal, reply)
    return output, accepted
