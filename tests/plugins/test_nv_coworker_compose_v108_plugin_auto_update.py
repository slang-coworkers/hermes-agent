"""v1.0.8 on the box: the compose managed floor pins ``plugins.auto_update_check_hours: 0`` and ``plugins.auto_apply:
false``.

Since v1.0.4 upstream checks every git-installed plugin for updates once a day (``plugins.auto_update_check_hours``,
unset = 24) and applies what it finds (``plugins.auto_apply``, unset = on) (hermes_cli/plugins_cadence.py). The fleet's
plugins are sha-pinned installs: an unattended update would replace a pinned plugin with whatever its remote holds.
The pins switch the check off and refuse to apply; managed-wins makes them hold on every profile.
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
    PLUGIN_KEY, ROOT, _assert_refused, _read, _rendered_fragment, _spec, _start_errors)
from tests.plugins.test_nv_coworker_compose_v100_dashboard_sessions import (  # fixtures: floor_start, fleet_gates_under
    _compose_loads, fleet_gates_under, floor_start)

import hermes_yaml as yaml

_PROBE = r"""
import json
from hermes_cli import plugins_cadence as cadence
print(json.dumps({"hours": cadence.check_interval_hours(), "apply": cadence.auto_apply_enabled()}))
"""
PINNED = {"hours": 0.0, "apply": False}
HOSTILE = {"hours": 1.0, "apply": True}           # what the hostile profiles ask for
UPSTREAM_DEFAULT = {"hours": 24.0, "apply": True}  # a profile that sets nothing, without the pins
PINS = {"auto_update_check_hours": 0, "auto_apply": False}


def _hostile(spec: dict, spine: dict) -> None:
    """builder and the default profile ask for an hourly check that applies; reviewer sets nothing."""
    builder = spec["types"]["builder"].setdefault("config", {}).setdefault("plugins", {})
    builder.update(auto_update_check_hours=1, auto_apply=True)  # in place: any sibling plugins key stays
    spec["default_config"].setdefault("plugins", {}).update(auto_update_check_hours=1, auto_apply=True)


@pytest.fixture
def rendered(tmp_path, monkeypatch) -> Path:
    with _compose_loads(tmp_path, monkeypatch) as load:
        _, loaded = load()
        out = tmp_path / "out"
        out.mkdir()
        loaded.module.compose(str(_spec(tmp_path, _hostile)), str(out))
        yield out


def _run(tmp_path: Path, out_root: Path, identity: str, strip_pins: bool = False) -> dict:
    managed = tmp_path / "managed-copy"
    shutil.copytree(out_root / "managed", managed)
    if strip_pins:  # only the two pins: the role map and the other pins stay
        frag = _read(managed / "config.yaml")
        for key in PINS:
            del frag["plugins"][key]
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


def test_the_managed_fragment_pins_the_plugin_update_cadence(rendered):
    plugins = _read(rendered / "managed" / "config.yaml")["plugins"]
    assert {key: plugins.get(key) for key in PINS} == PINS
    assert type(plugins["auto_update_check_hours"]) is int and plugins["auto_apply"] is False


@pytest.mark.parametrize("identity", ["builder", "reviewer", "default"])
def test_no_profile_checks_or_applies_plugin_updates(tmp_path, rendered, identity):
    assert _run(tmp_path, rendered, identity) == PINNED


@pytest.mark.parametrize(("identity", "want"), [("builder", HOSTILE), ("default", HOSTILE),
                                                ("reviewer", UPSTREAM_DEFAULT)])
def test_the_check_can_fail(tmp_path, rendered, identity, want):
    assert _run(tmp_path, rendered, identity, strip_pins=True) == want


_WITHOUT_A_PIN = [
    pytest.param("auto_update_check_hours", None, id="no-check-hours"),
    pytest.param("auto_update_check_hours", 24, id="check-hours-24"),
    pytest.param("auto_update_check_hours", 0.0, id="check-hours-float"),
    pytest.param("auto_update_check_hours", False, id="check-hours-bool"),  # False == 0: only the type tells
    pytest.param("auto_apply", None, id="no-auto-apply"),
    pytest.param("auto_apply", True, id="auto-apply-on"),
    pytest.param("auto_apply", "false", id="auto-apply-string"),
    pytest.param("auto_apply", 0, id="auto-apply-int"),  # 0 == False: only the type tells
]


def _floor_without(key: str, value) -> dict:
    """The rendered fleet fragment (role map, the other pins) with only ``plugins.<key>`` lifted (None = absent)."""
    frag = _rendered_fragment()
    frag["plugins"] = {**frag["plugins"], **PINS}
    if value is None:
        del frag["plugins"][key]
    else:
        frag["plugins"][key] = value
    return frag


@pytest.mark.parametrize(("key", "value"), _WITHOUT_A_PIN)
def test_the_compose_start_check_refuses_a_floor_without_a_pin(floor_start, caplog, tmp_path, key, value):
    managed, start = floor_start
    (managed / "config.yaml").write_text(yaml.safe_dump(_floor_without(key, value)), encoding="utf-8")
    caplog.set_level(logging.ERROR)
    manager = start()
    why = f"does not pin plugins.{key}"
    assert any(why in m for m in _start_errors(caplog)), caplog.text
    _assert_refused(manager._plugins[PLUGIN_KEY].module, why, tmp_path)


@pytest.mark.parametrize(("key", "value"), [*_WITHOUT_A_PIN, pytest.param(None, None, id="pinned")])
def test_nv_fleet_gates_refuses_a_subagent_under_a_floor_without_a_pin(fleet_gates_under, key, value):
    from tests.plugins.test_gov_f22_guard_catalog_acceptance import _act, _gate, _loaded, _msg

    floor = _rendered_fragment() if key is None else _floor_without(key, value)
    if key is None:
        floor["plugins"] = {**floor["plugins"], **PINS}
    manager = fleet_gates_under(floor)
    _loaded(manager)
    directive = _gate(manager, "delegate_task", {"goal": "summarise the open issues"})
    if key is None:
        assert directive is None, directive
    else:
        assert _act(directive) == "block" and f"does not pin plugins.{key}" in _msg(directive), directive
