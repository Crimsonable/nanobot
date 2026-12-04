import json
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from adapter_harness import FACTORIES, Harness, bucket_config
from jsonschema import Draft202012Validator
from referencing import Registry, Resource


@pytest.fixture(autouse=True)
def live_python_binary(request, monkeypatch):
    if request.node.get_closest_marker("live"):
        # The image default is /usr/local/bin/python; developer/CI venvs differ.
        monkeypatch.setenv("PYTHON_BINARY", sys.executable)


def pytest_generate_tests(metafunc):
    if "driver_harness" in metafunc.fixturenames:
        selected = metafunc.config.getoption("--agent-backend") or list(FACTORIES)
        unknown = set(selected) - FACTORIES.keys()
        if unknown:
            raise pytest.UsageError(
                f"Unknown driver harness: {sorted(unknown)}; available: {sorted(FACTORIES)}"
            )
        metafunc.parametrize("driver_harness", selected, indirect=True)


@pytest_asyncio.fixture
async def driver_harness(request, tmp_path):
    harness = FACTORIES[request.param](bucket_config(tmp_path))
    try:
        yield harness
    finally:
        await harness.close()


@pytest_asyncio.fixture
async def adapter(tmp_path):
    harness = Harness(bucket_config(tmp_path))
    try:
        yield harness
    finally:
        await harness.close()


@pytest.fixture
def harness_factory(tmp_path):
    # Async context management is left to callers so migration can hold two buckets.
    return lambda name, kind: FACTORIES[kind](bucket_config(tmp_path / name))


@pytest.fixture(scope="session")
def event_validator():
    root = Path(__file__).resolve().parents[2] / "docs/protocol"
    schemas = {
        p.name: json.loads(p.read_text(encoding="utf-8"))
        for p in root.glob("opencode-*.schema.json")
    }
    registry = Registry().with_resources(
        (name, Resource.from_contents(schema)) for name, schema in schemas.items()
    )
    return Draft202012Validator(schemas["opencode-v1-events.schema.json"], registry=registry)
