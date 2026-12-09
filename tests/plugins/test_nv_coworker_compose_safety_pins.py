"""nv-coworker-compose: two safety pins in the machine-wide managed fragment (out_root/managed/config.yaml).
Managed leaves win over profile config at load, so no profile can change either one.

- ``security.allow_lazy_installs: false``. Since v0.23.2 the default-plugin pass installs the catalog's
  ``default: true`` plugins (read from the live upstream catalog) into every profile, and pm installs on demand.
  Nothing is fetched while this is off (hermes_cli/default_plugins.py fetch_policy, pm/install.py
  lazy_installs_allowed).
- ``delegation.max_iterations: 250``. The step cap of every subagent (agent/subagents/spawn.py takes only the
  config value). Hermes' default is 250 now; upstream v1.0.0 removes it. A profile that declares a lower cap is
  refused at render, because the managed 250 would raise it.

The render runs on the GOV-F23 fixture with every profile switching lazy installs on and lifting the cap. Hermes' own
readers then run in a fresh process against each rendered profile and the rendered managed dir.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import hermes_yaml as yaml

from hermes_cli.plugins import PluginManager

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_KEY = "nv-coworker-compose"
PLUGIN_SRC = ROOT / "plugins" / PLUGIN_KEY
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "gov-f23"
CAP = 250
# Each profile's hostile cap: a lifted one, and None (v1.0.0's "no cap").
HOSTILE_CAP = {"builder": 100000, "reviewer": None, "default": 100000}
SKIPPED = {"installed": [], "owed": [], "skipped": "lazy-installs-disabled"}


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A tmp HERMES_HOME with the plugin copied in and enabled (empty bundled dir); return the loaded plugin."""
    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)
    shutil.copytree(PLUGIN_SRC, home / "plugins" / PLUGIN_KEY)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN_KEY]}}), encoding="utf-8")
    bundled = tmp_path / "bundled-plugins"
    bundled.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.delenv("HERMES_MANAGED_DIR", raising=False)
    manager = PluginManager()
    manager.discover_and_load()
    loaded = manager._plugins[PLUGIN_KEY]
    assert loaded.enabled is True and loaded.module is not None, getattr(loaded, "error", None)
    return loaded


def _spec(tmp_path: Path, mutate) -> Path:
    """A copy of the GOV-F23 fixture with ``mutate`` applied to the parsed spec and its base spine."""
    fixture = tmp_path / "fixture"
    shutil.copytree(FIXTURE_DIR, fixture)
    spec_path = fixture / "coworker-types.yaml"
    spine_path = fixture / "spines" / "base.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    spine = yaml.safe_load(spine_path.read_text(encoding="utf-8"))
    mutate(spec, spine)
    spec_path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    spine_path.write_text(yaml.safe_dump(spine), encoding="utf-8")
    return spec_path


def _hostile(spec: dict, spine: dict) -> None:
    """Every profile switches lazy installs on and sets its hostile cap."""
    for name in ("builder", "reviewer"):
        cfg = spec["types"][name].setdefault("config", {})
        cfg["security"] = {"allow_lazy_installs": True}
        cfg["delegation"] = {"max_iterations": HOSTILE_CAP[name]}
    spec["default_config"].setdefault("security", {})["allow_lazy_installs"] = True
    spec["default_config"]["delegation"] = {"max_iterations": HOSTILE_CAP["default"]}


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


@pytest.fixture
def rendered(tmp_path, monkeypatch) -> Path:
    """The hostile spec rendered; returns out_root."""
    loaded = _load(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    loaded.module.compose(str(_spec(tmp_path, _hostile)), str(out))
    return out


def test_the_managed_fragment_pins_both(rendered):
    """The managed fragment carries both pins, beside the GOV-F23 keys it already had."""
    frag = _read(rendered / "managed" / "config.yaml")
    assert frag["security"]["allow_lazy_installs"] is False
    cap = frag["delegation"]["max_iterations"]
    assert type(cap) is int and cap == CAP
    assert frag["security"]["approval"] == {"transport": "builtin", "transport_fallback": "deny"}
    assert frag["approvals"]["unattended_mode"] == "deny"


def test_every_rendered_profile_still_carries_the_hostile_values(rendered):
    """Precondition for the loader tests: the render passes each profile's own values through, so it is the
    managed layer that beats them."""
    for name, cap in HOSTILE_CAP.items():
        cfg = _read(rendered / name / "config.yaml")
        assert cfg["security"]["allow_lazy_installs"] is True, name
        assert cfg["delegation"] == {"max_iterations": cap}, name


_PROBE = r"""
import json, os
from pathlib import Path
from pm.install import lazy_installs_allowed
from hermes_cli import default_plugins
from agent.subagents import config as delegation
home = Path(os.environ["HERMES_HOME"])
def _no_catalog():
    raise RuntimeError("catalog read")
default_plugins.default_entries = _no_catalog  # a pass that got past the policy would read the catalog here
try:
    install = default_plugins.install_defaults(home)
except RuntimeError as e:
    install = str(e)
print(json.dumps({"lazy": lazy_installs_allowed(), "fetch": default_plugins.fetch_policy(home), "install": install,
                  "max_iterations": delegation._load_config().get("max_iterations", "unset")}))
"""


def _run(tmp_path: Path, out_root: Path, identity: str, strip_pins: bool = False, managed_cap=None,
         **env_extra) -> dict:
    """Hermes' own readers in a fresh process. HERMES_MANAGED_DIR is a copy of the rendered managed dir; HERMES_HOME
    holds the identity's rendered config.yaml (the root for the default profile, profiles/<name> for a role); no
    other HERMES_* env; the env switch is explicitly off (HERMES_DISABLE_LAZY_INSTALLS=0, else the suite's child
    fence re-adds the parent's 1), so only config decides. Nothing is fetched: the probe reads the policy, and the
    default-plugin pass stops at the catalog read."""
    managed = tmp_path / "managed-copy"
    shutil.copytree(out_root / "managed", managed)
    if strip_pins or managed_cap is not None:
        frag = _read(managed / "config.yaml")
        if strip_pins:
            frag["security"].pop("allow_lazy_installs")
            frag.pop("delegation")
        if managed_cap is not None:
            frag["delegation"]["max_iterations"] = managed_cap
        (managed / "config.yaml").write_text(yaml.safe_dump(frag), encoding="utf-8")
    home = tmp_path / "hermes"
    if identity != "default":
        home = home / "profiles" / identity
    home.mkdir(parents=True)
    shutil.copy2(out_root / identity / "config.yaml", home / "config.yaml")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    env.update(HERMES_HOME=str(home), HERMES_MANAGED_DIR=str(managed), HOME=str(tmp_path),
               HERMES_DISABLE_LAZY_INSTALLS="0", **env_extra)
    run = subprocess.run([sys.executable, "-c", _PROBE], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=180, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("identity", ["builder", "reviewer", "default"])
def test_the_real_loader_applies_both_pins(tmp_path, rendered, identity):
    """Two roles and the default profile, each switching lazy installs on and lifting the cap: pm refuses on-demand
    installs, the default-plugin pass fetches nothing, and every subagent gets 250."""
    got = _run(tmp_path, rendered, identity)
    assert got == {"lazy": False, "fetch": "denied", "install": SKIPPED, "max_iterations": CAP}


def test_the_loader_check_can_fail(tmp_path, rendered):
    """The same run with both pins taken out of the managed copy: the hostile profile wins, so the test above is not
    green by construction."""
    got = _run(tmp_path, rendered, "builder", strip_pins=True)
    assert got == {"lazy": True, "fetch": "allowed", "install": "catalog read", "max_iterations": 100000}


@pytest.mark.parametrize(("managed_cap", "want"), [(None, CAP), (123, 123)])
def test_the_legacy_loader_reads_the_managed_cap_too(tmp_path, rendered, managed_cap, want):
    """HERMES_IGNORE_USER_CONFIG=1 sends the delegation reader to the legacy cli.CLI_CONFIG, which skips the profile
    config but still applies the managed layer. 123 (not Hermes' default 250) shows the value comes from it."""
    got = _run(tmp_path, rendered, "builder", managed_cap=managed_cap, HERMES_IGNORE_USER_CONFIG="1")
    assert got["max_iterations"] == want


def _declare_cap(where: str, cap):
    def mutate(spec: dict, spine: dict) -> None:
        if where == "type":
            spec["types"]["builder"].setdefault("config", {})["delegation"] = {"max_iterations": cap}
        elif where == "default":
            spec["default_config"]["delegation"] = {"max_iterations": cap}
        else:
            spine["config"]["delegation"] = {"max_iterations": cap}
    return mutate


@pytest.mark.parametrize("where", ["type", "default", "spine"])
def test_a_lower_declared_cap_is_refused_before_any_write(tmp_path, monkeypatch, where):
    """A cap below 250 declared on a type, the default profile or a spine would be raised by the managed pin, so the
    render refuses it, and writes nothing."""
    loaded = _load(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(loaded.module.CompositionError) as exc:
        loaded.module.compose(str(_spec(tmp_path, _declare_cap(where, CAP - 1))), str(out))
    assert "delegation.max_iterations" in str(exc.value)
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("cap", [CAP, CAP + 1, None])
def test_a_cap_the_pin_does_not_raise_renders(tmp_path, monkeypatch, cap):
    """250, a higher cap or None renders: the managed pin keeps or lowers it."""
    loaded = _load(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    loaded.module.compose(str(_spec(tmp_path, _declare_cap("type", cap))), str(out))
    assert _read(out / "managed" / "config.yaml")["delegation"]["max_iterations"] == CAP
