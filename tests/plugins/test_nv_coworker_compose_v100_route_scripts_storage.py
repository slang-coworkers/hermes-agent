"""v1.0.0 risk 2 (debt before v0.27.0): the CI-gate route scripts take the WAL helper from ``sqlite_support``, not
from the ``hermes_state`` stand-in. v1.0.0 keeps ``hermes_state`` (byte-identical to v0.23.6) only as a deprecated
forwarder that is removed in v0.27.0; each use emits a DeprecationWarning naming ``sqlite_support``.
"""
import ast
import sys
import types
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "plugins" / "nv-coworker-compose" / "route_scripts"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module} | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}


@pytest.mark.parametrize("name", ["check_gate.py", "pr_ci_gate.py"])
def test_no_route_script_imports_hermes_state(name):
    assert "hermes_state" not in _imports(SCRIPTS / name)


class _Tripwire(types.ModuleType):
    # hermes_state warns only once per process (_first_warning), so a warnings filter alone depends on test
    # order. Any name read from this stand-in fails the test instead.
    def __getattr__(self, name):
        raise AssertionError(f"route script read hermes_state.{name}")


@pytest.mark.parametrize("name", ["check_gate", "pr_ci_gate"])
def test_the_gate_db_opens_in_wal_without_a_deprecation(tmp_path, monkeypatch, name):
    import importlib.util
    monkeypatch.setitem(sys.modules, "hermes_state", _Tripwire("hermes_state"))
    spec = importlib.util.spec_from_file_location(f"v100_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        conn = module._open_gate(tmp_path / "gate.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() in ("wal", "delete")
        assert conn.execute("SELECT count(*) FROM pr_gate").fetchone()[0] == 0
    finally:
        conn.close()
