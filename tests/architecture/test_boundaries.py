"""Executable dependency rules for adding agent implementations safely."""

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.architecture


def imports(path):
    module = ".".join(path.relative_to(ROOT).with_suffix("").parts)
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = "." * node.level + (node.module or "")
            yield importlib.util.resolve_name(name, package) if node.level else name
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            function = (
                node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            )
            if function in {"import_module", "__import__"} and isinstance(node.args[0].value, str):
                yield node.args[0].value


@pytest.mark.parametrize(
    "package,forbidden",
    [
        ("agent_backend", ("agent_adapter", "channel_gateway", "container_up")),
        ("channel_gateway", ("agent_adapter", "container_up")),
        ("container_up", ("agent_adapter", "channel_gateway")),
    ],
)
def test_business_packages_depend_only_on_shared_contract(package, forbidden):
    violations = [
        (str(path.relative_to(ROOT)), target)
        for path in (ROOT / package).rglob("*.py")
        for target in imports(path)
        if any(target == p or target.startswith(p + ".") for p in forbidden)
    ]
    assert violations == []


def test_adapter_core_does_not_import_concrete_drivers():
    paths = [*(ROOT / "agent_adapter").glob("*.py"), ROOT / "agent_adapter/drivers/base.py"]
    violations = [
        (path.name, target)
        for path in paths
        for target in imports(path)
        if target.startswith("agent_adapter.drivers.") and target != "agent_adapter.drivers.base"
    ]
    assert violations == []


def test_services_import_with_all_concrete_drivers_unavailable():
    script = """
import importlib.abc
import sys
class BlockDrivers(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("agent_adapter.drivers.") and fullname != "agent_adapter.drivers.base":
            raise AssertionError("eager engine dependency: " + fullname)
sys.meta_path.insert(0, BlockDrivers())
import container_up.server
import channel_gateway.server
import agent_adapter.server
assert "agent_adapter.drivers.opencode.driver" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
