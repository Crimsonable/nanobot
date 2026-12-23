"""Associate child work with its input, independently of session reuse."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import NamedTuple

from agent_backend.models import digest

log = logging.getLogger(__name__)
ORPHAN_GRACE_SECONDS = 60


def request_owner(message):
    value = ((message.get("metadata") or {}).get("managed") or {}).get("request_id")
    return value if isinstance(value, str) and value else None


def latest_owner(history):
    return next((request_owner(m) for m in reversed(history) if m["type"] == "user"), None)


class JobKey(NamedTuple):
    id: str
    parent: str
    child: str
    started: int


@dataclass
class Sample:
    signature: str
    since: float
    confirmed: bool = False


@dataclass
class TurnScope:
    request_id: str
    created: int
    owners: dict[str, str | None] = field(default_factory=dict)
    interrupted: bool = False

    def foreign(self, sid):
        return self.owners.get(sid) not in (None, self.request_id)

    def snapshot(self, tree):
        # Ignore updates to other turns, but always detect new children.
        return {s["id"]: s.get("time") for s in tree if not self.foreign(s["id"])}

    def timeline(self, sid, history, start, end):
        self.owners[sid] = latest_owner(history)
        owner = None
        visible = []
        for message in history:
            if message["type"] == "user":
                owner = request_owner(message)
            if owner in (None, self.request_id) and start <= message["time"]["created"] < end:
                visible.append(message)
        return visible

    def includes_job(self, job):
        # A reused child can have a new owner while its previous notification remains.
        key = generation(job)
        if key and self.owners.get(key.child) and key.started < self.created:
            return False
        return not self.foreign(job.get("childSessionID") or job.get("sessionID"))


def generation(job) -> JobKey | None:
    """A child ID alone is reused across successive subagent invocations."""
    if job.get("kind") != "subagent" or job.get("status") != "running":
        return None
    started = (job.get("time") or {}).get("started")
    ids = job.get("id"), job.get("sessionID"), job.get("childSessionID")
    if all(isinstance(s, str) and s for s in ids) and type(started) is int and started > 0:
        return JobKey(*ids, started)
    return None


class JobWatch:
    """A read-only view of the foreground server's durable job list.

    A plain 2.5.1 'serve' does not resume workers from the previous process.
    Never interrupt, delete or replay work on the strength of elapsed time.
    """

    def __init__(self):
        self.inherited: set[JobKey] = set()
        self.samples: dict[JobKey, Sample] = {}

    def begin(self, jobs):
        self.inherited = {key for j in jobs if (key := generation(j))}
        self.samples.clear()

    @contextmanager
    def probing(self, sessions=None):
        try:
            yield
        except Exception:
            # Never count an interval with failed native reads as inactivity.
            self.reset(sessions)
            raise

    def refresh(self, jobs):
        present = {generation(job) for job in jobs}
        self.inherited.intersection_update(present)
        for key in self.samples.keys() - present:
            self.samples.pop(key)

    def reset(self, sessions=None):
        if sessions is None:
            self.samples.clear()
        else:
            for key in list(self.samples):
                if key.parent in sessions or key.child in sessions:
                    self.samples.pop(key)

    def check(self, key, evidence):
        now = monotonic()
        signature = digest(evidence)
        previous = self.samples.get(key)
        if not previous or previous.signature != signature:
            self.samples[key] = Sample(signature, now)
            return False
        if now - previous.since < ORPHAN_GRACE_SECONDS:
            return False
        if not previous.confirmed:
            log.warning("Ignoring inactive subagent job child=%s started=%s inherited=%s",
                        key.child, key.started, key in self.inherited)
            previous.confirmed = True
        return True

    def confirmed(self, jobs):
        # An event or another observer can reset a sample during the final reads.
        return all((sample := self.samples.get(generation(job))) and sample.confirmed for job in jobs)
