"""Shared access logging for CU and bucket runtime."""

import json
import logging
import time
from copy import deepcopy

from uvicorn.config import LOGGING_CONFIG


_timing_log = logging.getLogger("request_timing")


def request_stage(request_id: str, stage: str, **fields) -> None:
    if _timing_log.isEnabledFor(logging.INFO):
        _timing_log.info("request_timing %s", json.dumps({
            "at_ms": time.time_ns() // 1_000_000, "request_id": request_id, "stage": stage, **fields,
        }, ensure_ascii=True, separators=(",", ":")))


class HealthAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn access arguments: client, method, request target, version, status.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            path = str(record.args[2]).split("?", 1)[0]
            return path not in {"/health/live", "/health/ready"}
        return True


def access_log_config() -> dict:
    config = deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["health_access"] = {"()": HealthAccessFilter}
    config["handlers"]["access"]["filters"] = ["health_access"]
    return config
