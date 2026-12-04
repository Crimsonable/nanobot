"""Test taxonomy for both legacy regressions and reusable adapter acceptance."""

from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--agent-backend",
        action="append",
        default=[],
        metavar="NAME",
        help="Select a registered driver harness for conformance tests; repeat for multiple backends",
    )


def pytest_collection_modifyitems(items):
    architecture = {
        "test_adapter_packaging",
        "test_entrypoints",
        "test_k8s_storage",
        "test_individual_mounts",
        "test_frontend_config",
        "test_frontend_registry",
        "test_removed_contracts",
    }
    protocol = {
        "test_contracts",
        "test_legacy_events",
        "test_native_http",
        "test_native_reply",
        "test_request_model",
    }
    for item in items:
        path = Path(str(item.path))
        if path.stem.endswith("_live"):
            item.add_marker(pytest.mark.live)
        elif path.stem in architecture:
            item.add_marker(pytest.mark.architecture)
        elif path.stem in protocol:
            item.add_marker(pytest.mark.protocol)
        elif not any(
            item.get_closest_marker(name)
            for name in (
                "architecture",
                "protocol",
                "conformance",
                "recovery",
                "business",
                "driver",
            )
        ):
            item.add_marker(pytest.mark.business)
