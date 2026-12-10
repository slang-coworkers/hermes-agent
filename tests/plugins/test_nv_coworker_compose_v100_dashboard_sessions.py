"""v1.0.0 risk 5 on the box: the compose managed floor pins ``dashboard.sessions: legacy``.

Upstream v1.0.0 adds ``dashboard.sessions`` (unset = ``gateway``): a standalone ``hermes serve`` / ``hermes dashboard``
relays every Desktop ``/api/ws`` socket to the gateway of the same home and starts an on-demand
``gateway run --sessions-only`` when none answers (hermes_cli/web_server_session_relay.py). The box's Desktop serve
would change flow on the upgrade. The pin keeps today's in-process path; managed-wins makes it hold on every profile.
On v0.23.6 the key has no reader, so the pin changes nothing there.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.plugins.test_nv_coworker_compose_safety_pins import (
    ROOT, _load, _load_with_manager, _read, _rendered_fragment, _spec, _start_errors)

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


@pytest.fixture
def rendered(tmp_path, monkeypatch) -> Path:
    loaded = _load(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    loaded.module.compose(str(_spec(tmp_path, _hostile)), str(out))
    return out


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

    def start():
        invalidate_managed_cache()
        return _load_with_manager(tmp_path, monkeypatch, managed_dir=managed)[0]

    yield managed, start
    invalidate_managed_cache()


@pytest.mark.parametrize("dashboard", _WITHOUT_THE_PIN)
def test_the_compose_start_check_refuses_a_floor_without_the_pin(floor_start, caplog, dashboard):
    managed, start = floor_start
    (managed / "config.yaml").write_text(yaml.safe_dump(_floor_without_the_pin(dashboard)), encoding="utf-8")
    caplog.set_level(logging.ERROR)
    start()
    assert any("does not pin dashboard.sessions" in m for m in _start_errors(caplog)), caplog.text


@pytest.mark.parametrize("dashboard", [*_WITHOUT_THE_PIN, pytest.param({"sessions": "legacy"}, id="pinned")])
def test_nv_fleet_gates_refuses_a_subagent_under_a_floor_without_the_pin(tmp_path, monkeypatch, dashboard):
    from hermes_cli.managed_scope import invalidate_managed_cache
    from tests.plugins.test_gov_f22_guard_catalog_acceptance import _load as load_fleet_gates

    managed = tmp_path / "managed-dir"
    managed.mkdir()
    (managed / "config.yaml").write_text(yaml.safe_dump(_floor_without_the_pin(dashboard)), encoding="utf-8")
    module = load_fleet_gates(tmp_path, monkeypatch)._plugins["nv-fleet-gates"].module
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    invalidate_managed_cache()
    try:
        reason = module._delegation_floor_refusal()
    finally:
        invalidate_managed_cache()
    if dashboard == {"sessions": "legacy"}:
        assert reason is None
    else:
        assert reason and "does not pin dashboard.sessions" in reason, reason
