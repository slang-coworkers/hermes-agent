"""v1.0.0 risk 5 on the box: the compose managed floor pins ``dashboard.sessions: legacy``.

Upstream v1.0.0 adds ``dashboard.sessions`` (unset = ``gateway``): a standalone ``hermes serve`` / ``hermes dashboard``
relays every Desktop ``/api/ws`` socket to the gateway of the same home and starts an on-demand
``gateway run --sessions-only`` when none answers (hermes_cli/web_server_session_relay.py). The box's Desktop serve
would change flow on the upgrade. The pin keeps today's in-process path; managed-wins makes it hold on every profile.
On v0.23.6 the key has no reader, so the pin changes nothing there.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.plugins.test_nv_coworker_compose_safety_pins import ROOT, _load, _read, _spec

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
    if strip_pin:
        frag = _read(managed / "config.yaml")
        frag.pop("dashboard", None)
        ((frag.get("plugins") or {}).get("entries") or {}).get("nv-fleet-gates", {}).get("settings", {}).pop(
            "profile_roles", None)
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
