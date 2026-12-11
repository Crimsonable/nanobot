"""Summarize request_timing log messages from Gateway, CU and Adapter."""
import fileinput
import json
import math
from collections import defaultdict


INTERVALS = (
    ("queue", "gateway_inbound", "gateway_dispatch"),
    ("placement", "gateway_dispatch", "bucket_ready"),
    ("admission", "bucket_ready", "adapter_accepted"),
    ("execution_to_text", "adapter_accepted", "first_text_committed"),
    ("text_to_stream", "first_text_committed", "stream_first_text"),
    ("inbound_to_stream_text", "gateway_inbound", "stream_first_text"),
    ("inbound_to_stream_result", "gateway_inbound", "stream_result"),
    ("execution_to_terminal", "adapter_accepted", "adapter_terminal"),
    ("inbound_to_gateway_result", "gateway_inbound", "gateway_result"),
    ("inbound_to_channel", "gateway_inbound", "channel_delivered"),
)


def _timing_events(lines):
    for line in lines:
        _, marker, message = line.partition("request_timing ")
        if not marker:
            continue
        try:
            event = json.loads(message)
        except ValueError:
            continue
        if (isinstance(event, dict) and isinstance(event.get("request_id"), str)
                and isinstance(event.get("stage"), str) and isinstance(event.get("at_ms"), int)):
            yield event


def summarize(lines):
    requests = defaultdict(lambda: defaultdict(list))
    for event in _timing_events(lines):
        requests[event["request_id"]][event["stage"]].append(event)
    samples = defaultdict(list)
    for stages in requests.values():
        # Multiple submissions with the same ID cannot be assigned to a single attempt.
        if len(stages["gateway_inbound"]) != 1:
            continue
        first = {name: min(events, key=lambda e: e["at_ms"]) for name, events in stages.items() if events}
        admission = first.get("adapter_accepted")
        ready = [e for e in stages["bucket_ready"] if e.get("bucket_start") in ("cold", "warm")
                 and (not admission or e.get("bucket_id") == admission.get("bucket_id"))]
        if not ready:
            continue
        first["bucket_ready"] = max(ready, key=lambda e: e["at_ms"])
        bucket_start = first["bucket_ready"]["bucket_start"]
        streamed = first.get("stream_first_text")
        if streamed and streamed.get("sequence") != first.get("first_text_committed", {}).get("sequence"):
            del first["stream_first_text"]
        for metric, start, end in INTERVALS:
            if start not in first or end not in first:
                continue
            elapsed = first[end]["at_ms"] - first[start]["at_ms"]
            if elapsed >= 0:
                samples[bucket_start, metric].append(elapsed)
    return samples


def main():
    with fileinput.input(encoding="utf-8") as lines:
        samples = summarize(lines)
    print("bucket\tinterval\tn\tp50_ms\tp95_ms")
    for bucket in ("cold", "warm"):
        for metric, _, _ in INTERVALS:
            values = sorted(samples.get((bucket, metric), ()))
            if values:
                size = len(values)
                print(bucket, metric, size, values[math.ceil(.5 * size) - 1],
                      values[math.ceil(.95 * size) - 1], sep="\t")


if __name__ == "__main__":
    main()
