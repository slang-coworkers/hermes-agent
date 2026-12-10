"""v1.0.0 risk 2 (debt before v0.27.0): the CI-gate route scripts take the WAL helper from ``sqlite_support``, not
from the ``hermes_state`` stand-in. v1.0.0 keeps ``hermes_state`` (byte-identical to v0.23.6) only as a deprecated
forwarder that is removed in v0.27.0; each use emits a DeprecationWarning naming ``sqlite_support``.

Both ways a route script opens its gate store run for real with every ``hermes_state`` import attempt recorded and
refused (a caught import is still recorded): an explicit path (tests, local runs) and the production store under the
profile's plugin data. Each must open through ``sqlite_support.apply_wal_with_fallback`` on the connection it returns.
"""
import importlib.util
import os
import sqlite3
import sys
import warnings
from pathlib import Path
from unittest import mock

import pytest

import sqlite_support

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "plugins" / "nv-coworker-compose" / "route_scripts"
GATE_DB = "loop-f40-ci-gate.db"
PRODUCTION_LABEL = f"plugin-data/nv-coworker-compose/{GATE_DB}"


class _HermesStateTripwire:
    """First finder on ``sys.meta_path``: records every attempt to import ``hermes_state`` (static, dynamic, or
    inside a ``try``/``except ImportError``) and refuses it."""

    def __init__(self):
        self.attempts: list[str] = []

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "hermes_state" or fullname.startswith("hermes_state."):
            self.attempts.append(fullname)
            raise ModuleNotFoundError(f"No module named {fullname!r} (test tripwire)", name=fullname)
        return None


@pytest.fixture
def hermes_state_attempts(monkeypatch):
    """The cached module is dropped so every import reaches the finders; both are restored at teardown."""
    for key in [k for k in sys.modules if k == "hermes_state" or k.startswith("hermes_state.")]:
        monkeypatch.delitem(sys.modules, key)
    tripwire = _HermesStateTripwire()
    monkeypatch.setattr(sys, "meta_path", [tripwire, *sys.meta_path])
    return tripwire.attempts


@pytest.fixture
def wal_spy(monkeypatch):
    # In place before the script loads, so a module-scope import of the helper is seen too.
    spy = mock.Mock(wraps=sqlite_support.apply_wal_with_fallback)
    monkeypatch.setattr(sqlite_support, "apply_wal_with_fallback", spy)
    return spy


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"v100_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _open(module, path):
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        return module._open_gate(path)


def _main_file(conn: sqlite3.Connection) -> str:
    return next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")


def _assert_gate_store(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() in ("wal", "delete")
    assert conn.execute("SELECT count(*) FROM pr_gate").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM green").fetchone()[0] == 0


@pytest.mark.parametrize("name", ["check_gate", "pr_ci_gate"])
def test_an_explicit_gate_path_opens_through_sqlite_supports_wal_helper(tmp_path, hermes_state_attempts, wal_spy,
                                                                         name):
    module = _load(name)
    assert hermes_state_attempts == []
    conn = _open(module, tmp_path / "gate.db")
    try:
        assert hermes_state_attempts == []
        wal_spy.assert_called_once_with(conn, db_label=GATE_DB)
        assert os.path.realpath(_main_file(conn)) == os.path.realpath(tmp_path / "gate.db")
        _assert_gate_store(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("name", ["check_gate", "pr_ci_gate"])
def test_the_production_gate_store_opens_without_hermes_state(hermes_state_attempts, wal_spy, name):
    from plugins.plugin_storage import plugin_data_dir

    module = _load(name)
    assert hermes_state_attempts == []
    conn = _open(module, None)
    try:
        assert hermes_state_attempts == []
        wal_spy.assert_called_once_with(conn, db_label=PRODUCTION_LABEL)
        expected = plugin_data_dir("nv-coworker-compose") / GATE_DB
        assert os.path.realpath(_main_file(conn)) == os.path.realpath(expected)
        assert str(expected).startswith(os.environ["HERMES_HOME"])  # the test's isolated home, never a real one
        _assert_gate_store(conn)
    finally:
        conn.close()
