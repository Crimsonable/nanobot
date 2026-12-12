"""Local CU microbenchmarks. From the repo root run python -m scripts.benchmark_control.

Uses a temporary SQLite DB. Add --scheduler-only to skip OpenSSL and loopback HTTPS.
Run the same script with each revision, including the first TLS handshake in each run.
"""
import argparse
import asyncio
import math
import ssl
import subprocess
import tempfile
from pathlib import Path
from time import perf_counter_ns

from agent_backend.config import BucketSettings, ControlConfig
from agent_backend.models import Identity, Submit
from container_up.server import ControlService


def report(name, samples):
    ordered = sorted(samples)
    p50, p95 = (ordered[math.ceil(len(ordered) * q) - 1] / 1e6 for q in (.50, .95))
    print(f"{name}: n={len(samples)} p50={p50:.4f}ms p95={p95:.4f}ms")


async def benchmark_http(root, service):
    cert, key = root / "loopback.pem", root / "loopback.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    connections = 0

    async def respond(reader, writer):
        nonlocal connections
        connections += 1
        try:
            while await reader.readline():
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0, ssl=tls) as server:
        pool = service.config.bucket_pool
        pool.api_url = f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        pool.ca_file, pool.token_file = cert, root / "token"
        pool.token_file.write_text("local-benchmark")
        samples = []
        try:
            for _ in range(100):
                start = perf_counter_ns()
                response = await service.pool.manager.request("GET", "/api")
                samples.append(perf_counter_ns() - start)
                assert response.json() == {}
        finally:
            await service.pool.close()
        report("HTTPS GET", samples)
        print(f"TLS connections: {connections}")


def benchmark_scheduler(service):
    identity = Identity(frontend_id="web", user_id="local")
    capacity = service.config.bucket_pool.max_sessions_per_bucket
    for previous, count in ((0, 100), (100, 1000)):
        with service.db.transaction():
            for i in range(previous, count):
                bucket = f"b{i // capacity}"
                if i % capacity == 0:
                    service.db.put("bucket", bucket, service.pool.new_bucket(bucket, identity, "pool"))
                submit = Submit(request_id=str(i), identity=identity, chat_id=str(i), content="a" * 2048)
                service.db.put("binding", submit.session_key, {
                    "bucket_id": bucket, "session_key": submit.session_key,
                    "identity": identity.model_dump(), "chat_id": submit.chat_id,
                })
                service.db.put("request", submit.request_id, {
                    "bucket_id": bucket, "request_id": submit.request_id, "submit": submit.model_dump(),
                })
        assert service.pool.busy("b0")
        samples = []
        for _ in range(200):
            start = perf_counter_ns()
            result = service.pool.busy("empty-bucket")
            samples.append(perf_counter_ns() - start)
            assert not result
        report(f"busy(), {count} pending", samples)
        for chat in ("0", "new"):
            samples = []
            for _ in range(100):
                start = perf_counter_ns()
                binding = service.pool.reserve(identity, chat)
                with service.db.transaction():
                    service.pool.release(binding["session_key"])
                samples.append(perf_counter_ns() - start)
                assert bool(service.db.get("binding", binding["session_key"])) == (chat == "0")
            kind = "active" if chat == "0" else "new"
            report(f"reserve + release ({kind}), {count} pending", samples)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scheduler-only", action="store_true", help="skip loopback TLS and OpenSSL")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        service = ControlService(ControlConfig(
            state_root=root, frontends={"web": {"provider": "web"}},
            bucket_templates={"web": BucketSettings(workspace_root=root / "users")},
        ))
        try:
            if not args.scheduler_only:
                await benchmark_http(root, service)
            benchmark_scheduler(service)
        finally:
            service.db.close()


if __name__ == "__main__":
    asyncio.run(main())
