"""Frozen OpenCode-compatible event profile consumed by every frontend."""

# Required top-level properties. Native extensions cannot introduce new event
# names without a protocol/profile revision. Nested payloads retain V1 fields.
EVENT_PROPERTIES = {
    "message.updated": ("info",),
    "message.part.updated": ("part",),
    "message.part.delta": ("sessionID", "messageID", "partID", "field", "delta"),
    "session.status": ("sessionID", "status"),
    "session.idle": ("sessionID",),
    "session.error": ("sessionID", "error"),
    "session.compacted": ("sessionID",),
    "session.created": ("info",),
    "session.updated": ("info",),
    "session.deleted": ("info",),
    "permission.asked": ("id", "sessionID", "permission", "patterns", "always", "metadata"),
    "permission.replied": ("sessionID",),
    "question.asked": ("id", "sessionID", "questions"),
    "question.replied": ("requestID", "sessionID", "answers"),
    "question.rejected": ("requestID", "sessionID"),
}


def event_schema():
    objects = {"info", "part", "status", "error", "metadata"}
    arrays = {"patterns", "always", "questions", "answers"}
    variants = []
    for kind, fields in EVENT_PROPERTIES.items():
        variant = {"type": "object", "required": ["id", "type", "properties"],
            "additionalProperties": False, "properties": {
                "id": {"type": "string", "minLength": 1}, "type": {"const": kind},
                "properties": {"type": "object", "required": list(fields), "properties": {
                    field: {"type": "object" if field in objects else "array" if field in arrays else "string"}
                    for field in fields}}}}
        payload = variant["properties"]["properties"]["properties"]
        if kind == "message.updated":
            payload["info"] = {"$ref": "opencode-v1-message.schema.json"}
        elif kind == "message.part.updated":
            payload["part"] = {"$ref": "opencode-v1-part.schema.json"}
        variants.append(variant)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Agent Protocol 1.0 / opencode-v1 event", "oneOf": variants}
