"""v1.0.0 risk 5 on the box: the compose managed floor pins ``dashboard.sessions: legacy``.

Upstream v1.0.0 adds ``dashboard.sessions`` (unset = ``gateway``): a standalone ``hermes serve`` / ``hermes dashboard``
relays every Desktop ``/api/ws`` socket to the gateway of the same home and starts an on-demand
``gateway run --sessions-only`` when none answers (hermes_cli/web_server_session_relay.py). The box's Desktop serve
would change flow on the upgrade. The pin keeps today's in-process path; managed-wins makes it hold on every profile.
On v0.23.6 the key has no reader, so the pin changes nothing there.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.plugins.test_nv_coworker_compose_safety_pins import (
    PLUGIN_KEY, ROOT, _assert_refused, _load_with_manager, _read, _rendered_fragment, _spec, _start_errors)

import hermes_yaml as yaml

_PROBE = r"""
import json
from types import SimpleNamespace
from hermes_cli import web_server_session_relay as relay
started = []
relay.SessionRelay.start = lambda self: started.append("relay")  # record only: no thread, no dial, no gateway
app = SimpleNamespace(state=SimpleNamespace(session_authority=None, gateway_runner=None))
made = relay.start_session_relay(app)
print(json.dumps({"mode": relay.sessions_mode(), "relay": made is not None, "started": started}))
"""
LEGACY = {"mode": "legacy", "relay": False, "started": []}
RELAYED = {"mode": "gateway", "relay": True, "started": ["relay"]}


def _hostile(spec: dict, spine: dict) -> None:
    """Every profile asks for the gateway relay."""
    for name in ("builder", "reviewer"):
        spec["types"][name].setdefault("config", {})["dashboard"] = {"sessions": "gateway"}
    spec["default_config"]["dashboard"] = {"sessions": "gateway"}


@contextlib.contextmanager
def _compose_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``load(managed_dir=None)``: load compose through its own PluginManager. Every manager is owned from the moment
    it exists (before discovery), so a load that fails after the package import is purged and unloaded on exit too."""
    managers: list = []

    def load(managed_dir: Path | None = None):
        return _load_with_manager(tmp_path, monkeypatch, managed_dir=managed_dir, owner=managers)

    try:
        yield load
    finally:
        _unload(managers)


@pytest.fixture
def rendered(tmp_path, monkeypatch) -> Path:
    with _compose_loads(tmp_path, monkeypatch) as load:
        _, loaded = load()
        out = tmp_path / "out"
        out.mkdir()
        loaded.module.compose(str(_spec(tmp_path, _hostile)), str(out))
        yield out


def _run(tmp_path: Path, out_root: Path, identity: str, strip_pin: bool = False) -> dict:
    managed = tmp_path / "managed-copy"
    shutil.copytree(out_root / "managed", managed)
    if strip_pin:  # only the pin: the role map and the other pins stay
        frag = _read(managed / "config.yaml")
        del frag["dashboard"]["sessions"]
        (managed / "config.yaml").write_text(yaml.safe_dump(frag), encoding="utf-8")
    home = tmp_path / "hermes"
    if identity != "default":
        home = home / "profiles" / identity
    home.mkdir(parents=True)
    shutil.copy2(out_root / identity / "config.yaml", home / "config.yaml")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    env.update(HERMES_HOME=str(home), HERMES_MANAGED_DIR=str(managed), HOME=str(tmp_path))
    run = subprocess.run([sys.executable, "-c", _PROBE], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=180, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_the_managed_fragment_pins_legacy(rendered):
    assert _read(rendered / "managed" / "config.yaml")["dashboard"] == {"sessions": "legacy"}


@pytest.mark.parametrize("identity", ["builder", "reviewer", "default"])
def test_serve_keeps_its_chats_in_process(tmp_path, rendered, identity):
    assert _read(rendered / identity / "config.yaml")["dashboard"] == {"sessions": "gateway"}  # the hostile value
    assert _run(tmp_path, rendered, identity) == LEGACY


def test_the_check_can_fail(tmp_path, rendered):
    assert _run(tmp_path, rendered, "builder", strip_pin=True) == RELAYED


_WITHOUT_THE_PIN = [pytest.param(None, id="no-dashboard"), pytest.param({}, id="no-sessions"),
                    pytest.param({"sessions": "gateway"}, id="gateway")]


def _floor_without_the_pin(dashboard) -> dict:
    """The rendered fleet fragment (role map, the other pins) with only dashboard.sessions lifted."""
    frag = _rendered_fragment()
    if dashboard is None:
        del frag["dashboard"]
    else:
        frag["dashboard"] = dashboard
    return frag


def _unload(managers: list) -> None:
    """A standalone PluginManager is not one the suite reset visits: purge its plugin package and submodules from
    sys.modules, then unload it, while the test's environment is still in place."""
    from hermes_cli.plugins import _clear_plugin_submodules

    for manager in managers:
        _clear_plugin_submodules(manager)
        manager.unload()


@pytest.fixture
def floor_start(tmp_path, monkeypatch):
    """A managed dir and ``start``: load compose through Hermes' PluginManager with HERMES_MANAGED_DIR at that dir,
    so register() runs the start-time check (the safety-pins suite's ``gate``, without its fragment)."""
    from hermes_cli.managed_scope import invalidate_managed_cache
    managed = tmp_path / "managed-dir"
    managed.mkdir()
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "0")
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS")
    invalidate_managed_cache()
    try:
        with _compose_loads(tmp_path, monkeypatch) as load:

            def start():
                invalidate_managed_cache()
                return load(managed)[0]

            yield managed, start
    finally:
        invalidate_managed_cache()


@pytest.mark.parametrize("dashboard", _WITHOUT_THE_PIN)
def test_the_compose_start_check_refuses_a_floor_without_the_pin(floor_start, caplog, tmp_path, dashboard):
    managed, start = floor_start
    (managed / "config.yaml").write_text(yaml.safe_dump(_floor_without_the_pin(dashboard)), encoding="utf-8")
    caplog.set_level(logging.ERROR)
    manager = start()
    assert any("does not pin dashboard.sessions" in m for m in _start_errors(caplog)), caplog.text
    # The refusal is enforced, not only logged: every on-demand install is off and onboarding refuses.
    _assert_refused(manager._plugins[PLUGIN_KEY].module, "does not pin dashboard.sessions", tmp_path)


def test_a_compose_load_that_fails_after_the_import_is_still_purged_and_unloaded(tmp_path, monkeypatch):
    """The fixtures' loader owns each manager before discovery: when register() raises after the package import
    (so the enabled check fails), the imported package and submodules still leave sys.modules on exit."""
    import tests.plugins.test_nv_coworker_compose_safety_pins as pins

    broken = tmp_path / "broken-compose"
    shutil.copytree(pins.PLUGIN_SRC, broken)
    init = broken / "__init__.py"
    init.write_text(init.read_text(encoding="utf-8") + "\n\ndef register(ctx):  # replaces the real one\n"
                    "    raise RuntimeError('register fails after the package import')\n", encoding="utf-8")
    monkeypatch.setattr(pins, "PLUGIN_SRC", broken)
    package = "hermes_plugins.nv_coworker_compose"
    for name in [n for n in sys.modules if n == package or n.startswith(package + ".")]:
        monkeypatch.delitem(sys.modules, name)  # an earlier test's copy: out of the way, put back at teardown
    before = set(sys.modules)
    with _compose_loads(tmp_path, monkeypatch) as load:
        with pytest.raises(AssertionError, match="register fails after the package import"):
            load()
        left = sorted(n for n in set(sys.modules) - before if n.startswith("hermes_plugins."))
        assert any(n.endswith(".compose") for n in left), left  # the import happened: something to purge
    assert not [n for n in left if n in sys.modules]


@pytest.fixture
def fleet_gates_under(tmp_path, monkeypatch):
    """``load(floor)``: write ``floor`` as the managed fragment, point HERMES_MANAGED_DIR at it BEFORE plugin
    discovery, and load nv-fleet-gates through Hermes' PluginManager; the manager is unloaded at teardown, and the
    product-hook registry's published name is put back as it was (a first load publishes its own copy there)."""
    from hermes_cli.managed_scope import invalidate_managed_cache
    from tests.plugins.test_gov_f22_guard_catalog_acceptance import _load as load_fleet_gates

    managed = tmp_path / "managed-dir"
    managed.mkdir()
    managers = []
    monkeypatch.setitem(sys.modules, "nv_fleet_gates_product_hooks", sys.modules.get("nv_fleet_gates_product_hooks"))
    if sys.modules["nv_fleet_gates_product_hooks"] is None:
        monkeypatch.delitem(sys.modules, "nv_fleet_gates_product_hooks")

    def load(floor: dict):
        (managed / "config.yaml").write_text(yaml.safe_dump(floor), encoding="utf-8")
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
        invalidate_managed_cache()
        managers.append(load_fleet_gates(tmp_path, monkeypatch))
        return managers[-1]

    try:
        yield load
    finally:
        _unload(managers)
        invalidate_managed_cache()


@pytest.mark.parametrize("dashboard", [*_WITHOUT_THE_PIN, pytest.param({"sessions": "legacy"}, id="pinned")])
def test_nv_fleet_gates_refuses_a_subagent_under_a_floor_without_the_pin(fleet_gates_under, dashboard):
    from tests.plugins.test_gov_f22_guard_catalog_acceptance import _act, _gate, _loaded, _msg

    manager = fleet_gates_under(_floor_without_the_pin(dashboard))
    _loaded(manager)  # enabled, no load error, and its pre_tool_call veto is registered
    directive = _gate(manager, "delegate_task", {"goal": "summarise the open issues"})
    if dashboard == {"sessions": "legacy"}:
        assert directive is None, directive
    else:
        assert _act(directive) == "block" and "does not pin dashboard.sessions" in _msg(directive), directive
