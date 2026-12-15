from types import SimpleNamespace

import pytest
from adapter_harness import REQUIRED, ReferenceDriver, bucket_config

from agent_adapter import drivers

pytestmark = pytest.mark.architecture


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(drivers, "DRIVERS", {})
    return drivers


@pytest.mark.parametrize("factory", [ReferenceDriver, "adapter_harness:ReferenceDriver"])
def test_registered_factory_receives_configuration_and_is_resolved_lazily(
    registry, factory, tmp_path
):
    registry.register_driver("new-agent", factory)
    config = bucket_config(tmp_path)
    config.adapter.backend = "new-agent"
    driver = registry.create_driver(config, "callback-token")
    assert isinstance(driver, ReferenceDriver) and driver.config is config
    with pytest.raises(ValueError, match="already registered"):
        registry.register_driver("new-agent", factory)


def test_unknown_backend_fails_without_silent_fallback(registry, tmp_path):
    with pytest.raises(ValueError, match="not installed"):
        registry.create_driver(bucket_config(tmp_path), "token")


@pytest.mark.parametrize("capability", REQUIRED)
@pytest.mark.parametrize("invalid", [False, None, 1, "true"])
def test_missing_or_non_boolean_required_capability_is_rejected(
    registry, tmp_path, capability, invalid
):
    caps = dict.fromkeys(REQUIRED, True)
    caps[capability] = invalid
    registry.register_driver("opencode", lambda *_: SimpleNamespace(capabilities=caps))
    with pytest.raises(ValueError, match="required protocol capability"):
        registry.create_driver(bucket_config(tmp_path), "token")
