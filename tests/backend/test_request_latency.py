import json

from scripts.request_latency import summarize


def test_latency_pairs_one_attempt_and_matching_frames_from_interleaved_logs():
    def trace(rid, stage, at, **fields):
        return "INFO:request_timing:request_timing " + json.dumps({
            "request_id": rid, "stage": stage, "at_ms": at, **fields,
        })

    logs = [
        trace("one", "stream_first_text", 210, sequence=4),
        trace("one", "bucket_ready", 120, bucket_id="other", bucket_start="cold"),
        trace("one", "gateway_inbound", 100),
        trace("one", "bucket_ready", 130, bucket_id="b", bucket_start="warm"),
        trace("one", "adapter_accepted", 140, bucket_id="b"),
        trace("one", "first_text_committed", 200, sequence=4),
        trace("two", "gateway_inbound", 300),
        trace("two", "bucket_ready", 310, bucket_id="other", bucket_start="cold"),
        trace("two", "first_text_committed", 330, sequence=5),
        trace("two", "stream_first_text", 350, sequence=7),
        trace("two", "stream_result", 375),
        trace("retry", "gateway_inbound", 400), trace("retry", "gateway_inbound", 450),
        trace("retry", "bucket_ready", 460, bucket_id="b", bucket_start="warm"),
        trace("retry", "gateway_result", 500),
        "unrelated log", "request_timing {}",
    ]
    samples = summarize(logs)
    assert samples == {
        ("warm", "admission"): [10], ("warm", "execution_to_text"): [60],
        ("warm", "text_to_stream"): [10], ("warm", "inbound_to_stream_text"): [110],
        ("cold", "inbound_to_stream_result"): [75],
    }
