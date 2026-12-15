"""Drivers are loaded only inside the bucket Adapter process."""
from importlib import import_module

DRIVERS = {"opencode": "agent_adapter.drivers.opencode.driver:OpenCodeDriver"}


def register_driver(name, factory):
    if name in DRIVERS:
        raise ValueError(f"Agent backend already registered: {name}")
    DRIVERS[name] = factory


def create_driver(config, token):
    backend = config.adapter.backend
    if backend not in DRIVERS:
        raise ValueError(f"Agent backend is not installed: {backend}")
    factory = DRIVERS[backend]
    if isinstance(factory, str):
        module, name = factory.split(":", 1)
        factory = getattr(import_module(module), name)
    driver = factory(config, token)
    required = {"sessions", "requests", "cancel", "snapshots", "events", "recovery"}
    if not all(driver.capabilities.get(key) is True for key in required):
        raise ValueError("Agent driver is missing a required protocol capability")
    return driver
