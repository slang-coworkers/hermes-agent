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
import logging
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
    return _load_with_manager(tmp_path, monkeypatch)[1]


def _compose_of(loaded):
    """The plugin's compose submodule, as the loader imported it."""
    return sys.modules[f"{loaded.module.__name__}.compose"]


def _load_with_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_dir: Path | None = None,
                       owner: list | None = None):
    """``_load``, also returning the PluginManager. ``managed_dir`` is HERMES_MANAGED_DIR while register() runs.
    ``owner``: the caller's list of managers to unload at teardown; the manager joins it as soon as it exists, before
    discovery, so a load that fails after the package import is still the caller's to purge and unload."""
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
    if managed_dir is not None:
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))
    manager = PluginManager()
    if owner is not None:
        owner.append(manager)
    manager.discover_and_load()
    loaded = manager._plugins[PLUGIN_KEY]
    assert loaded.enabled is True and loaded.module is not None, getattr(loaded, "error", None)
    return manager, loaded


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
import json, os, threading
from pathlib import Path
from unittest.mock import MagicMock, patch
import pm.install as pm_install
from pm.install import lazy_installs_allowed
from hermes_cli import default_plugins
from agent.subagents import config as delegation
from agent.subagents.spawn import delegate_task
home = Path(os.environ["HERMES_HOME"])
def _no_catalog():
    raise RuntimeError("catalog read")
default_plugins.default_entries = _no_catalog  # a pass that got past the policy would read the catalog here
try:
    install = default_plugins.install_defaults(home)
except RuntimeError as e:
    install = str(e)
def _no_fetch(*_a, **_k):
    raise RuntimeError("fetch")
pm_install._install = _no_fetch  # an on-demand install that got past the policy would fetch here
try:
    pm_install.ensure("ripgrep", base_env={})  # missing from the empty store (HERMES_RUNTIME_DIR)
    ensure = "already installed"
except pm_install.InstallError as e:
    ensure = "refused" if "lazy installs are disabled" in str(e) else str(e)
except RuntimeError as e:
    ensure = str(e)
parent = MagicMock()
parent.base_url, parent.api_key, parent.provider = "https://openrouter.ai/api/v1", "probe", "openrouter"
parent.api_mode, parent.model, parent.platform = "chat_completions", "probe/model", "cli"
parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
parent._session_db, parent._delegate_depth, parent._active_children = None, 0, []
parent._active_children_lock = threading.Lock()
parent._print_fn = parent.tool_progress_callback = parent.thinking_callback = None
class _Built(Exception):
    pass
seen = {}
def _child(*_a, **kwargs):  # the real spawn path reaches the child's constructor; nothing runs after it
    seen["max_iterations"] = kwargs.get("max_iterations", "no max_iterations kwarg")
    raise _Built()
with patch("run_agent.AIAgent", side_effect=_child):
    try:
        delegate_task(goal="probe", parent_agent=parent, max_iterations=100000)  # a caller's cap is ignored
    except _Built:
        pass
child_cap = seen.get("max_iterations", "no child built")
print(json.dumps({"lazy": lazy_installs_allowed(), "fetch": default_plugins.fetch_policy(home), "install": install,
                  "ensure": ensure, "max_iterations": delegation._load_config().get("max_iterations", "unset"),
                  "child_max_iterations": child_cap}))
"""


def _run(tmp_path: Path, out_root: Path, identity: str, strip_pins: bool = False, managed_cap=None,
         unname_fleet: bool = False, **env_extra) -> dict:
    """Hermes' own readers in a fresh process. HERMES_MANAGED_DIR is a copy of the rendered managed dir; HERMES_HOME
    holds the identity's rendered config.yaml (the root for the default profile, profiles/<name> for a role); besides
    HERMES_RUNTIME_DIR (below), no other HERMES_* env; the env switch is explicitly off (HERMES_DISABLE_LAZY_INSTALLS=0, else the suite's child
    fence re-adds the parent's 1), so only config decides. Nothing is fetched: the default-plugin pass stops at the
    catalog read, and pm.ensure of a package missing from the store stops at the fetch (HERMES_RUNTIME_DIR points
    PM at an empty store, so a stamped install's populated store cannot answer first). delegate_task builds a
    subagent through its real path, with a caller cap of 100000, up to the child's AIAgent constructor (a mock that
    records its max_iterations and stops the spawn)."""
    managed = tmp_path / "managed-copy"
    shutil.copytree(out_root / "managed", managed)
    if strip_pins or managed_cap is not None or unname_fleet:
        frag = _read(managed / "config.yaml")
        if strip_pins:  # idempotent: a fragment without the pins (the base) is left as it is
            frag.get("security", {}).pop("allow_lazy_installs", None)
            frag.pop("delegation", None)
        if unname_fleet:  # a fragment that names no fleet: the start check then asks for no pins
            ((frag.get("plugins") or {}).get("entries") or {}).get("nv-fleet-gates", {}).get("settings", {}).pop(
                "profile_roles", None)
        if managed_cap is not None:
            frag.setdefault("delegation", {})["max_iterations"] = managed_cap
        (managed / "config.yaml").write_text(yaml.safe_dump(frag), encoding="utf-8")
    home = tmp_path / "hermes"
    if identity != "default":
        home = home / "profiles" / identity
    home.mkdir(parents=True)
    shutil.copy2(out_root / identity / "config.yaml", home / "config.yaml")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    env.update(HERMES_HOME=str(home), HERMES_MANAGED_DIR=str(managed), HOME=str(tmp_path),
               HERMES_RUNTIME_DIR=str(tmp_path / "pm-store"), HERMES_DISABLE_LAZY_INSTALLS="0", **env_extra)
    run = subprocess.run([sys.executable, "-c", _PROBE], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=180, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("identity", ["builder", "reviewer", "default"])
def test_the_real_loader_applies_both_pins(tmp_path, rendered, identity):
    """Two roles and the default profile, each switching lazy installs on and lifting the cap: pm refuses on-demand
    installs (pm.ensure of a missing package never reaches the fetch), the default-plugin pass fetches nothing, and
    the subagent delegate_task builds gets 250."""
    got = _run(tmp_path, rendered, identity)
    assert got == {"lazy": False, "fetch": "denied", "install": SKIPPED, "ensure": "refused", "max_iterations": CAP,
                   "child_max_iterations": CAP}


def test_the_loader_check_can_fail(tmp_path, rendered):
    """The same run with both pins taken out of a managed copy that names no fleet (so the plugin's start check asks
    for no pins): the hostile profile wins, so the test above is not green by construction."""
    got = _run(tmp_path, rendered, "builder", strip_pins=True, unname_fleet=True)
    assert got == {"lazy": True, "fetch": "allowed", "install": "catalog read", "ensure": "fetch",
                   "max_iterations": 100000, "child_max_iterations": 100000}


def test_a_fleet_fragment_without_the_pins_turns_lazy_installs_off_at_plugin_load(tmp_path, rendered):
    """codex r2 #2: the pins taken out of a fragment that still names the fleet. When the plugins load (delegate_task
    loads them), the start check refuses the fragment and switches lazy installs off for the process. The step cap is
    the hostile one here: delegation under such a fragment is refused by nv-fleet-gates' veto, which this direct
    delegate_task call does not pass through (test_nv_fleet_gates_acceptance covers it)."""
    got = _run(tmp_path, rendered, "builder", strip_pins=True)
    assert got["lazy"] is False and got["fetch"] == "denied"
    assert got["max_iterations"] == 100000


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


# A cap the managed 250 would raise (below it), or one that is not an integer: Hermes passes the declared value through
# as it is (10.0 runs 10 steps, true runs 1), so the managed int would change its meaning silently.
_REFUSED_CAPS = [CAP - 1, 0, -1, 10.0, True, False, "10", "300", 300.0, [300], {"n": 300}]


@pytest.mark.parametrize(("where", "cap"), [(w, CAP - 1) for w in ("type", "default", "spine")]
                         + [("type", c) for c in _REFUSED_CAPS[1:]] + [("default", 10.0), ("spine", True)])
def test_a_lower_declared_cap_is_refused_before_any_write(tmp_path, monkeypatch, where, cap):
    """A cap below 250, or a non-integer cap (float, bool, string, list, mapping), declared on a type, the default
    profile or a spine is refused at render, and nothing is written."""
    loaded = _load(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(loaded.module.CompositionError) as exc:
        loaded.module.compose(str(_spec(tmp_path, _declare_cap(where, cap))), str(out))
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


# --- profiles already on the target (codex r1 #4) -----------------------------------------------------------------


def _target(tmp_path: Path, caps: dict) -> Path:
    """A Hermes root: ``caps['default']`` goes in the root config.yaml, every other key in profiles/<key>/config.yaml.
    A value of ``...`` writes no delegation key; a ``bytes`` value is written as the raw file."""
    root = tmp_path / "target"
    for name, cap in caps.items():
        path = root / "config.yaml" if name == "default" else root / "profiles" / name / "config.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(cap, bytes):
            path.write_bytes(cap)
            continue
        cfg = {"model": {"default": "x"}} if cap is ... else {"delegation": {"max_iterations": cap}}
        path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return root


@pytest.mark.parametrize("name", ["default", "stray"])
@pytest.mark.parametrize("cap", [25, 10.0, True, "10"])
def test_a_profile_already_on_the_target_is_refused(tmp_path, monkeypatch, name, cap):
    """The managed fragment applies to every profile on the machine. A profile the render does not write (the root
    default, or a stray named one) with a cap the pin would raise or replace is refused, by name."""
    module = _compose_of(_load(tmp_path, monkeypatch))
    root = _target(tmp_path, {"default": ..., "fine": CAP + 1, name: cap})
    with pytest.raises(module.CompositionError) as exc:
        module.refuse_raised_caps_on_target(root)
    assert f"existing profile {name!r}" in str(exc.value) and "delegation.max_iterations" in str(exc.value)


def test_profiles_the_install_replaces_are_not_checked_and_valid_caps_pass(tmp_path, monkeypatch):
    """A profile the install overwrites with the render is skipped; absent, null, 250 and higher caps, an empty
    config and a profile dir without a config pass."""
    module = _compose_of(_load(tmp_path, monkeypatch))
    root = _target(tmp_path, {"default": None, "a": CAP, "b": CAP + 1, "c": ..., "d": b"", "builder": 25})
    (root / "profiles" / "no-config").mkdir()
    (root / "profiles" / ".deleted" / "old").mkdir(parents=True)
    (root / "profiles" / ".deleted" / "old" / "config.yaml").write_text("delegation: {max_iterations: 1}\n")
    module.refuse_raised_caps_on_target(root, replaced=["builder"])
    with pytest.raises(module.CompositionError, match="existing profile 'builder'"):
        module.refuse_raised_caps_on_target(root)


def test_dirs_core_does_not_resolve_as_named_profiles_are_not_checked(tmp_path, monkeypatch):
    """codex r2 #7: core always resolves ``default`` to the root config and lists only live dirs with a valid profile
    id (hermes_cli/profiles.py _iter_named_profile_dirs). A cap in profiles/default, under a name that is not a profile
    id, or in a tombstoned profile never loads, so it is not refused. A live profile reached through a symlink is
    still checked."""
    from hermes_constants import profile_tombstone_path
    module = _compose_of(_load(tmp_path, monkeypatch))
    root = _target(tmp_path, {"default": CAP, "Upper": 25, "gone": 25})
    (root / "profiles" / "default").mkdir()
    (root / "profiles" / "default" / "config.yaml").write_text("delegation: {max_iterations: 25}\n", encoding="utf-8")
    tomb = profile_tombstone_path(root / "profiles" / "gone")
    tomb.parent.mkdir(parents=True, exist_ok=True)
    tomb.write_bytes(b"incomplete\n")
    module.refuse_raised_caps_on_target(root)
    real = tmp_path / "elsewhere" / "linked"
    real.mkdir(parents=True)
    (real / "config.yaml").write_text("delegation: {max_iterations: 25}\n", encoding="utf-8")
    (root / "profiles" / "linked").symlink_to(real, target_is_directory=True)
    with pytest.raises(module.CompositionError, match="existing profile 'linked'"):
        module.refuse_raised_caps_on_target(root)


@pytest.mark.parametrize("raw", [b"delegation: [unclosed\n", b"- a list\n"])
def test_a_target_config_that_cannot_be_checked_is_refused(tmp_path, monkeypatch, raw):
    """A malformed or non-mapping profile config cannot be checked, so it is refused."""
    module = _compose_of(_load(tmp_path, monkeypatch))
    root = _target(tmp_path, {"stray": raw})
    with pytest.raises(module.CompositionError, match="existing profile 'stray'"):
        module.refuse_raised_caps_on_target(root)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_an_unreadable_target_config_is_refused(tmp_path, monkeypatch):
    module = _compose_of(_load(tmp_path, monkeypatch))
    root = _target(tmp_path, {"stray": CAP})
    cfg = root / "profiles" / "stray" / "config.yaml"
    cfg.chmod(0)
    try:
        with pytest.raises(module.CompositionError, match="existing profile 'stray'.*cannot be read"):
            module.refuse_raised_caps_on_target(root)
    finally:
        cfg.chmod(0o600)


# --- the OpenShell installer (codex r1 #1, #2, #4; the pins reach an installed box) ---------------------------------


def _installer():
    import importlib.util
    path = PLUGIN_SRC / "openshell" / "installer.py"
    spec = importlib.util.spec_from_file_location("nv_compose_safety_pins_installer", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rendered_fragment() -> dict:
    return {"security": {"allow_lazy_installs": False}, "delegation": {"max_iterations": CAP},
            "dashboard": {"sessions": "legacy"},
            "plugins": {"auto_update_check_hours": 0, "auto_apply": False,
                        "entries": {"nv-fleet-gates": {"settings": {"profile_roles": {"builder": "worker"}}}}}}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """An installer context: HERMES_HOME (the target root) and HERMES_MANAGED_DIR, a render out dir with a managed
    fragment, the file config backend."""
    from hermes_cli.managed_scope import invalidate_managed_cache
    home, managed, out = tmp_path / "home", tmp_path / "managed", tmp_path / "render"
    for d in (home, managed, out / "managed"):
        d.mkdir(parents=True)
    (out / "managed" / "config.yaml").write_text(yaml.safe_dump(_rendered_fragment()), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.delenv("HERMES_CONFIG_BACKEND", raising=False)
    invalidate_managed_cache()
    inst = _installer()
    ctx = {"home": str(home), "managed_dir": str(managed), "out": str(out), "spec": {}}
    yield inst, ctx, home, managed
    invalidate_managed_cache()


def _remote_backend(monkeypatch):
    """Select Hermes' real Remote Config backend, which does not apply the managed scope."""
    from hermes_cli import config_backend
    from plugins.config_backends import remote
    monkeypatch.setenv(config_backend.BACKEND_ENV, "remote")
    monkeypatch.delenv("HERMES_CONFIG_INSTANCE_ID", raising=False)
    monkeypatch.setattr(config_backend, "_BOOTSTRAPPED", True)
    remote._reset_for_tests()
    assert config_backend.get_config_backend().honors_managed_config() is False


def test_the_installer_mirror_of_the_pins_matches_compose(tmp_path, monkeypatch):
    """collect_home_state reads the home without importing compose, so it states the pins itself."""
    assert _installer()._SAFETY_PINS == _compose_of(_load(tmp_path, monkeypatch))._SAFETY_PINS_MANAGED


def test_the_managed_write_installs_the_pins_and_reads_them_back(box):
    """The write lands both pins, and Hermes' strict reader (as this user) reads them back."""
    inst, ctx, _home, managed = box
    inst._execute_step(inst.Step("# write managed", "managed_write"), ctx)
    written = _read(managed / "config.yaml")
    assert written["security"]["allow_lazy_installs"] is False and written["delegation"]["max_iterations"] == CAP


def test_a_managed_write_whose_result_lacks_the_pins_is_refused(box):
    """A render without the pins (an old compose) is refused before the write: the install fails, nothing is written."""
    inst, ctx, _home, managed = box
    (Path(ctx["out"]) / "managed" / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"entries": {}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="not installed.*does not pin"):
        inst._execute_step(inst.Step("# write managed", "managed_write"), ctx)
    assert not (managed / "config.yaml").exists()


@pytest.mark.parametrize("name", ["default", "stray"])
def test_the_install_refuses_a_lower_cap_already_on_the_box_before_any_write(box, name):
    """codex r1 #4: a profile on the box that the render does not replace, with a cap the fragment would raise, stops
    the install in the preflight (before any step) and again at the managed write."""
    inst, ctx, home, managed = box
    path = home / "config.yaml" if name == "default" else home / "profiles" / name / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"delegation": {"max_iterations": 25}}), encoding="utf-8")
    steps = [inst.Step(["hermes", "profile", "install", "out/builder", "--name", "builder", "-y"], "profile_install"),
             inst.Step("# write managed", "managed_write")]
    with pytest.raises(ValueError, match=f"existing profile {name!r}"):
        inst._preflight_managed_floor(steps, ctx)
    with pytest.raises(ValueError, match=f"existing profile {name!r}"):
        inst._execute_step(steps[1], ctx)
    assert not (managed / "config.yaml").exists()


def test_the_install_skips_the_profiles_it_replaces(box):
    """A spec role the plan (re)installs is overwritten by the render, so its old cap does not stop the install."""
    inst, ctx, home, managed = box
    old = home / "profiles" / "builder" / "config.yaml"
    old.parent.mkdir(parents=True)
    old.write_text(yaml.safe_dump({"delegation": {"max_iterations": 25}}), encoding="utf-8")
    steps = [inst.Step(["hermes", "profile", "install", "out/builder", "--name", "builder", "--force", "-y"],
                       "profile_force"),
             inst.Step("# write managed", "managed_write")]
    inst._preflight_managed_floor(steps, ctx)
    assert ctx["replaced_profiles"] == ["builder"]
    # The profile step runs before the managed write and replaces builder with the render (no lower cap).
    old.write_text(yaml.safe_dump({"model": {"default": "m"}}), encoding="utf-8")
    inst._execute_step(steps[1], ctx)
    assert _read(managed / "config.yaml")["delegation"]["max_iterations"] == CAP


def test_the_install_refuses_a_config_backend_that_ignores_the_fragment(box, monkeypatch):
    """codex r1 #1: under a backend that does not apply the managed scope (Remote Config) the install is refused."""
    inst, ctx, _home, managed = box
    _remote_backend(monkeypatch)
    try:
        with pytest.raises(ValueError, match="does not apply the managed fragment"):
            inst._preflight_managed_floor([inst.Step("# write managed", "managed_write")], ctx)
    finally:
        from plugins.config_backends import remote
        remote._reset_for_tests()
    assert not (managed / "config.yaml").exists()


def test_a_reinstall_of_a_box_installed_before_the_pins_writes_them(box):
    """An earlier install's fragment (roles, ssh hosts, approval floor, scan guard, no pins) is not 'installed', so a
    re-run plans the managed write that carries the pins to the box."""
    inst, _ctx, home, managed = box
    (home / "plugins").mkdir()
    spec_path = ROOT / "tests" / "e2e-scenarios" / "OSH-F64" / "spec" / "coworker-types.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    roles, hosts = inst._managed_fleet_maps(spec)
    old = {"approvals": {"mode": "smart"}, "security": {"approval": {"transport": "builtin"}},
           "plugins": {"scan_on_install": False,
                       "entries": {"nv-fleet-gates": {"settings": {"profile_roles": roles, "expected_ssh_host": hosts}}}}}
    (managed / "config.yaml").write_text(yaml.safe_dump(old), encoding="utf-8")
    state = inst.collect_home_state(spec, str(spec_path))
    assert state["managed_installed"] is False
    assert any(step.tag == "managed_write" for step in inst.build_plan(state, str(spec_path), "a" * 40))
    old["security"]["allow_lazy_installs"] = False
    old["delegation"] = {"max_iterations": CAP}
    (managed / "config.yaml").write_text(yaml.safe_dump(old), encoding="utf-8")
    assert inst.collect_home_state(spec, str(spec_path))["managed_installed"] is False  # v1.0.0 pin still missing
    old["dashboard"] = {"sessions": "legacy"}
    (managed / "config.yaml").write_text(yaml.safe_dump(old), encoding="utf-8")
    assert inst.collect_home_state(spec, str(spec_path))["managed_installed"] is False  # v1.0.8 pins still missing
    old["plugins"].update(auto_update_check_hours=0, auto_apply=False)
    (managed / "config.yaml").write_text(yaml.safe_dump(old), encoding="utf-8")
    assert inst.collect_home_state(spec, str(spec_path))["managed_installed"] is True


# --- codex r2: the managed write is checked before it publishes, and the box state that would defeat it is refused --


_MANAGED_WRITE = "# write managed"


def _pinned_existing(managed: Path) -> bytes:
    """An installed fragment carrying both pins and an operator key; returns its bytes."""
    data = {**_rendered_fragment(), "operator": {"keep": True}}
    (managed / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return (managed / "config.yaml").read_bytes()


def test_r2_1_a_render_that_would_lift_the_pins_never_reaches_the_installed_fragment(box):
    """codex r2 #1: the installed fragment holds the pins; a render with lazy installs on and a lifted cap is refused
    before the write, and the installed file keeps its bytes."""
    inst, ctx, _home, managed = box
    before = _pinned_existing(managed)
    hostile = {**_rendered_fragment(), "security": {"allow_lazy_installs": True}, "delegation": {"max_iterations": 100000}}
    (Path(ctx["out"]) / "managed" / "config.yaml").write_text(yaml.safe_dump(hostile), encoding="utf-8")
    with pytest.raises(ValueError, match="not installed.*does not pin"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert (managed / "config.yaml").read_bytes() == before


@pytest.mark.parametrize("prior", ["pinned", "absent"])
def test_r2_1_a_failed_read_back_restores_the_prior_fragment(box, monkeypatch, prior):
    """codex r2 #1: when the strict read-back after the write fails, the prior fragment (or its absence) comes back."""
    import types
    inst, ctx, _home, managed = box
    before = _pinned_existing(managed) if prior == "pinned" else None
    real = inst._load_compose()
    proxy = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    proxy.managed_policy_refusal = lambda **_kw: "forced read-back failure"
    monkeypatch.setattr(inst, "_load_compose", lambda: proxy)
    with pytest.raises(ValueError, match="not in force: forced read-back failure"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    if before is None:
        assert not (managed / "config.yaml").exists()
    else:
        assert (managed / "config.yaml").read_bytes() == before
    assert not (Path(ctx["home"]) / inst._FLOOR_MARKER).exists()


def test_r2_2_a_completed_managed_write_records_the_floor_marker(box):
    """codex r2 #2: the install records, outside the fragment, that the fleet's floor is installed."""
    inst, ctx, home, managed = box
    inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    marker = json.loads((home / inst._FLOOR_MARKER).read_text(encoding="utf-8"))
    assert marker == {"managed_config": str(managed / "config.yaml")}


def test_r2_3_an_install_from_a_named_profile_home_is_refused(box, monkeypatch):
    """codex r2 #3: with HERMES_HOME at <root>/profiles/launcher, the root's own config (cap 25) is under the managed
    fragment too. The install is refused before any step: it must run from the Hermes root."""
    inst, ctx, home, managed = box
    (home / "config.yaml").write_text(yaml.safe_dump({"delegation": {"max_iterations": 25}}), encoding="utf-8")
    launcher = home / "profiles" / "launcher"
    launcher.mkdir(parents=True)
    (launcher / "config.yaml").write_text(yaml.safe_dump({"model": {"default": "x"}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(launcher))
    ctx = {**ctx, "home": str(launcher)}
    with pytest.raises(ValueError, match="named profile home|existing profile 'default'"):
        inst._preflight_managed_floor([inst.Step(_MANAGED_WRITE, "managed_write")], ctx)
    with pytest.raises(ValueError, match="existing profile 'default'"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert not (managed / "config.yaml").exists()


def test_r2_3_the_publication_rescans_the_profiles_the_plan_replaced(box):
    """codex r2 #3: by the managed write the plan's profile installs have run, so the write rescans every profile under
    the root, the replaced ones included: an installed profile that kept a lower cap stops the write."""
    inst, ctx, home, managed = box
    steps = [inst.Step(["hermes", "profile", "install", "out/builder", "--name", "builder", "--force", "-y"],
                       "profile_force"),
             inst.Step(_MANAGED_WRITE, "managed_write")]
    inst._preflight_managed_floor(steps, ctx)
    installed = home / "profiles" / "builder" / "config.yaml"
    installed.parent.mkdir(parents=True)
    installed.write_text(yaml.safe_dump({"delegation": {"max_iterations": 25}}), encoding="utf-8")
    with pytest.raises(ValueError, match="existing profile 'builder'"):
        inst._execute_step(steps[1], ctx)
    assert not (managed / "config.yaml").exists()


@pytest.mark.parametrize("cap", [25, 10.0, "250"])
def test_r2_4_a_lower_cap_in_the_installed_fragment_is_not_raised(box, cap):
    """codex r2 #4: no profile declares a cap, the installed fragment pins 25 (or a non-integer). The merge would raise
    every profile to 250, so the preflight and the managed write refuse, and the installed file keeps its bytes."""
    inst, ctx, _home, managed = box
    (managed / "config.yaml").write_text(yaml.safe_dump({**_rendered_fragment(), "delegation": {"max_iterations": cap}}),
                                         encoding="utf-8")
    before = (managed / "config.yaml").read_bytes()
    with pytest.raises(ValueError, match="installed managed fragment"):
        inst._preflight_managed_floor([inst.Step(_MANAGED_WRITE, "managed_write")], ctx)
    with pytest.raises(ValueError, match="installed managed fragment"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert (managed / "config.yaml").read_bytes() == before


def _stat_as(monkeypatch, path: Path, uid: int, gid: int) -> None:
    """os.stat reports ``path`` as owned by uid/gid; every other path is the real stat."""
    real_stat, target = os.stat, os.path.realpath(path)

    def fake(p, *a, **kw):
        st = real_stat(p, *a, **kw)
        if os.path.realpath(p) == target:
            fields = list(st[:10])
            fields[4], fields[5] = uid, gid
            return os.stat_result(fields)
        return st
    monkeypatch.setattr(os, "stat", fake)


@pytest.mark.skipif(not hasattr(os, "chown"), reason="POSIX owners")
def test_r2_5_the_atomic_write_keeps_the_fragments_owner(box, monkeypatch):
    """codex r2 #5: a gateway-owned fragment replaced by the installer keeps its owner (and mode): the temp file is
    chowned to it before the rename, so root's write does not take the gateway's read access away."""
    inst, _ctx, _home, managed = box
    path = managed / "config.yaml"
    _pinned_existing(managed)
    path.chmod(0o640)
    _stat_as(monkeypatch, path, 4242, 4243)
    calls = []
    monkeypatch.setattr(os, "chown", lambda p, uid, gid: calls.append((Path(p).name, uid, gid)))
    inst._atomic_write_yaml(path, {"k": 1})
    assert calls == [("config.yaml.osh-f64.tmp", 4242, 4243)]
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(not hasattr(os, "chown"), reason="POSIX owners")
def test_r2_5_an_owner_the_installer_cannot_keep_refuses_the_write(box, monkeypatch):
    inst, _ctx, _home, managed = box
    path = managed / "config.yaml"
    before = _pinned_existing(managed)
    _stat_as(monkeypatch, path, 4242, 4243)

    def denied(*_a):
        raise PermissionError("not permitted")
    monkeypatch.setattr(os, "chown", denied)
    with pytest.raises(ValueError, match="cannot keep the owner"):
        inst._atomic_write_yaml(path, {"k": 1})
    assert path.read_bytes() == before
    assert not list(managed.glob("*.osh-f64.tmp"))


_GATEWAY_GROUPS = [4243, 4300]


def _gateway_passwd(monkeypatch, uid: int = 4242, gid: int = 4243, groups=None) -> None:
    """The user database proves the gateway's identity: a passwd entry ``gw`` for ``uid`` with primary ``gid``, and
    the group database gives ``groups``. Every other uid has no entry."""
    import pwd
    real_getpwuid = pwd.getpwuid
    entry = pwd.struct_passwd(("gw", "x", uid, gid, "", "/nonexistent", "/bin/false"))
    monkeypatch.setattr(pwd, "getpwuid", lambda u: entry if u == uid else real_getpwuid(u))
    monkeypatch.setattr(os, "getgrouplist", lambda name, g: list(groups if groups is not None else _GATEWAY_GROUPS)
                        if (name, g) == ("gw", gid) else [g], raising=False)


def _as_root_with_gateway(monkeypatch, inst, home: Path, uid: int = 4242, gid: int = 4243) -> list:
    """The installer runs as root (euid faked), the Hermes root is owned by the gateway uid/gid (stat faked), the user
    database proves the gateway's uid, gid and groups (faked), and the gateway-user read check is recorded; it
    answers ``Permission denied``."""
    _stat_as(monkeypatch, home, uid, gid)
    _gateway_passwd(monkeypatch, uid, gid)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    calls = []

    def read_as(path, u, g, groups):
        calls.append((str(path), u, g, list(groups)))
        return "Permission denied"
    monkeypatch.setattr(inst, "_read_as", read_as)
    return calls


def test_r2_5_a_fragment_the_gateway_user_cannot_read_fails_the_install(box, monkeypatch):
    """codex r2 #5 (r3 T6: runs as root or not; the euid and the read check are faked): the gateway runs as the owner
    of the Hermes root. When that is another user and it cannot read the written fragment, the install fails and the
    prior fragment comes back."""
    inst, ctx, home, managed = box
    before = _pinned_existing(managed)
    calls = _as_root_with_gateway(monkeypatch, inst, home)
    with pytest.raises(ValueError, match="gateway's user .*cannot read .*Permission denied"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert calls == [(str(managed / "config.yaml"), 4242, 4243, _GATEWAY_GROUPS)]
    assert (managed / "config.yaml").read_bytes() == before


def _phase_a_box(tmp_path, monkeypatch, mutate=None):
    """A fresh default home, a managed dir and a copy of the OSH-F64 spec (``mutate`` applied to the builder type's
    config); every executed step is recorded, none runs."""
    from hermes_cli.managed_scope import invalidate_managed_cache
    home, managed = tmp_path / "home", tmp_path / "managed"
    (home / "plugins").mkdir(parents=True)
    managed.mkdir()
    spec_dir = tmp_path / "spec"
    shutil.copytree(ROOT / "tests" / "e2e-scenarios" / "OSH-F64" / "spec", spec_dir)
    if mutate is not None:
        data = yaml.safe_load((spec_dir / "coworker-types.yaml").read_text(encoding="utf-8"))
        mutate(data)
        (spec_dir / "coworker-types.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.delenv("HERMES_CONFIG_BACKEND", raising=False)
    invalidate_managed_cache()
    inst = _installer()
    ran = []
    monkeypatch.setattr(inst, "_execute_step", lambda step, ctx: ran.append(step.tag))
    return inst, home, spec_dir / "coworker-types.yaml", ran


def test_r2_6_phase_a_refuses_a_lower_cap_on_the_box_before_it_changes_anything(tmp_path, monkeypatch):
    """codex r2 #6: Phase A (backup, scan guard, plugin installs) has no managed write, but Phase B will. A stray
    profile with cap 25 is refused before Phase A runs a step."""
    inst, home, spec_path, ran = _phase_a_box(tmp_path, monkeypatch)
    stray = home / "profiles" / "stray" / "config.yaml"
    stray.parent.mkdir(parents=True)
    stray.write_text(yaml.safe_dump({"delegation": {"max_iterations": 25}}), encoding="utf-8")
    with pytest.raises(ValueError, match="existing profile 'stray'"):
        inst.phase_a(str(spec_path), "a" * 40)
    assert ran == []


def test_r2_6_phase_a_refuses_a_spec_whose_render_phase_b_would_refuse(tmp_path, monkeypatch):
    """codex r2 #6: a declared cap below the pin is refused at render; Phase A renders the spec into a temp dir with the
    staged compose first, so it refuses before it changes the box."""
    def lower(data):
        role = next(iter(data["types"]))
        data["types"][role].setdefault("config", {})["delegation"] = {"max_iterations": 10}
    inst, _home, spec_path, ran = _phase_a_box(tmp_path, monkeypatch, lower)
    with pytest.raises(ValueError, match="does not render.*delegation.max_iterations"):
        inst.phase_a(str(spec_path), "a" * 40)
    assert ran == []


def test_r2_6_phase_a_still_runs_a_valid_install(tmp_path, monkeypatch):
    inst, _home, spec_path, ran = _phase_a_box(tmp_path, monkeypatch)
    inst.phase_a(str(spec_path), "a" * 40)
    assert "backup" in ran and "scan_guard_write" in ran


# --- codex r3: the marker backfill, the gateway's own read, the kept inode, the destination in Phase A -------------


def _installed_box(box) -> tuple:
    """A box installed before the floor marker existed: the OSH-F64 spec's fleet fragment with every pin in place."""
    inst, ctx, home, managed = box
    (home / "plugins").mkdir(exist_ok=True)
    spec_path = ROOT / "tests" / "e2e-scenarios" / "OSH-F64" / "spec" / "coworker-types.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    roles, hosts = inst._managed_fleet_maps(spec)
    frag = {"approvals": {"mode": "smart"}, "security": {"approval": {"transport": "builtin"},
                                                         "allow_lazy_installs": False},
            "delegation": {"max_iterations": CAP}, "dashboard": {"sessions": "legacy"},
            "plugins": {"scan_on_install": False, "auto_update_check_hours": 0, "auto_apply": False,
                        "entries": {"nv-fleet-gates": {"settings": {"profile_roles": roles, "expected_ssh_host": hosts}}}}}
    (managed / "config.yaml").write_text(yaml.safe_dump(frag), encoding="utf-8")
    return inst, ctx, home, managed, spec, spec_path


def test_r3_1_a_pinned_box_without_the_marker_plans_the_backfill(box):
    """codex r3 LBP1: a box set up at the round-2 head has the pins, so no managed write is planned and the marker
    was never written. The plan records it with its own verified step; with the marker, nothing is planned."""
    inst, _ctx, home, _managed, spec, spec_path = _installed_box(box)
    state = inst.collect_home_state(spec, str(spec_path))
    assert state["managed_installed"] is True and state["floor_marker"] is False
    tags = [step.tag for step in inst.build_plan(state, str(spec_path), "a" * 40)]
    assert "marker_backfill" in tags and "managed_write" not in tags
    (home / inst._FLOOR_MARKER).write_text("{}", encoding="utf-8")
    state = inst.collect_home_state(spec, str(spec_path))
    assert state["floor_marker"] is True
    assert "marker_backfill" not in [step.tag for step in inst.build_plan(state, str(spec_path), "a" * 40)]


def test_r3_1_the_backfill_verifies_and_records_the_marker_without_changing_the_fragment(box):
    inst, ctx, home, managed, _spec, _spec_path = _installed_box(box)
    before = (managed / "config.yaml").read_bytes()
    inst._execute_step(inst.Step("# backfill", "marker_backfill"), ctx)
    assert (managed / "config.yaml").read_bytes() == before
    assert json.loads((home / inst._FLOOR_MARKER).read_text(encoding="utf-8")) == {
        "managed_config": str(managed / "config.yaml")}


def test_r3_1_the_backfill_refuses_a_fragment_that_is_not_in_force(box, monkeypatch):
    """The backfill vouches for the fragment, so it runs the same read-back as the write: a fragment without the pins
    (or that the gateway's user cannot read) records no marker and fails the install."""
    inst, ctx, home, managed, _spec, _spec_path = _installed_box(box)
    data = _read(managed / "config.yaml")
    data["delegation"]["max_iterations"] = 100000
    (managed / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError, match="not in force.*does not pin delegation.max_iterations"):
        inst._execute_step(inst.Step("# backfill", "marker_backfill"), ctx)
    assert not (home / inst._FLOOR_MARKER).exists()
    data["delegation"]["max_iterations"] = CAP
    (managed / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    _as_root_with_gateway(monkeypatch, inst, home)
    with pytest.raises(ValueError, match="gateway's user .*cannot read"):
        inst._execute_step(inst.Step("# backfill", "marker_backfill"), ctx)
    assert not (home / inst._FLOOR_MARKER).exists()


def test_r3_2_the_gateway_read_check_is_the_gateway_users_own_read_of_the_configured_path(box, monkeypatch):
    """codex r3 LBP2: as root, the check runs a child as the gateway's uid, gid and groups on the configured path (not
    its resolution); a refusal from that child fails the install and restores the prior fragment."""
    inst, ctx, home, managed = box
    before = _pinned_existing(managed)
    _stat_as(monkeypatch, home, 4242, 4243)
    _gateway_passwd(monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    runs = []

    def run(argv, **kw):
        runs.append((list(argv), {k: kw.get(k) for k in ("user", "group", "extra_groups")}))
        return subprocess.CompletedProcess(argv, 1, None, "head: cannot open: Permission denied")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="uid 4242.*cannot read .*Permission denied"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert len(runs) == 1
    argv, ids = runs[0]
    assert argv[-1] == str(managed / "config.yaml")
    assert ids == {"user": 4242, "group": 4243, "extra_groups": _GATEWAY_GROUPS}
    assert (managed / "config.yaml").read_bytes() == before


def _probe_identity() -> tuple:
    """The identity the real read check runs as: this user when not root; uid/gid 65534 when root (root can switch)."""
    if os.geteuid() == 0:
        return 65534, 65534, [65534]
    return os.geteuid(), os.getegid(), [os.getegid()]


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX users")
def test_r3_2_the_real_read_check_walks_the_configured_path(tmp_path):
    """codex r3 LBP2 (r3 T6: runs as root or not): a fragment path that is a symlink inside a dir the reader cannot
    enter is unreadable even though its target is world-readable. The real check (no fakes) sees that; a mode-bit walk
    of the resolved path did not."""
    import tempfile
    inst = _installer()
    base = Path(tempfile.mkdtemp(prefix="r3-read-", dir="/tmp" if os.geteuid() == 0 else str(tmp_path)))
    try:
        base.chmod(0o755)
        (base / "open").mkdir(mode=0o755)
        target = base / "open" / "config.yaml"
        target.write_text("k: 1\n", encoding="utf-8")
        target.chmod(0o644)
        (base / "closed").mkdir()
        (base / "closed" / "config.yaml").symlink_to(target)
        (base / "closed").chmod(0o000)
        ident = _probe_identity()
        assert inst._read_as(target, *ident) is None
        assert inst._read_as(base / "closed" / "config.yaml", *ident)
    finally:
        (base / "closed").chmod(0o755)
        shutil.rmtree(base, ignore_errors=True)


def test_r3_2_another_installing_user_cannot_vouch_for_the_gateway(box, monkeypatch):
    """Only root can run the read as another user: an install by a third user is refused and restored, not guessed."""
    inst, ctx, home, managed = box
    before = _pinned_existing(managed)
    _stat_as(monkeypatch, home, 4242, 4243)
    monkeypatch.setattr(os, "geteuid", lambda: 4000, raising=False)
    with pytest.raises(ValueError, match="only root can check"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert (managed / "config.yaml").read_bytes() == before


def _fail_read_back(monkeypatch, inst) -> None:
    import types
    real = inst._load_compose()
    proxy = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("__")})
    proxy.managed_policy_refusal = lambda **_kw: "forced read-back failure"
    monkeypatch.setattr(inst, "_load_compose", lambda: proxy)


def test_r3_3_a_failed_publication_puts_back_the_original_inode(box, monkeypatch, tmp_path):
    """codex r3 LBP3: the prior fragment comes back as its own inode (owner, mode, ACL and xattrs with it), not as a
    copy of its bytes; no backup link or temp file is left. A second link outside the managed dir holds the original
    inode, so the comparison cannot pass by inode-number reuse."""
    inst, ctx, _home, managed = box
    path = managed / "config.yaml"
    before = _pinned_existing(managed)
    path.chmod(0o640)
    original = tmp_path / "original-inode"
    os.link(path, original)
    _fail_read_back(monkeypatch, inst)
    with pytest.raises(ValueError, match="forced read-back failure"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert os.path.samefile(path, original)
    assert path.read_bytes() == before and path.stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in managed.iterdir()) == ["config.yaml"]


@pytest.mark.parametrize("outcome", ["written", "restored"])
def test_r3_3_a_symlinked_fragment_stays_a_symlink(box, monkeypatch, tmp_path, outcome):
    inst, ctx, _home, managed = box
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real = real_dir / "config.yaml"
    real.write_text(yaml.safe_dump({**_rendered_fragment(), "operator": {"keep": True}}), encoding="utf-8")
    before = real.read_bytes()
    original = tmp_path / "original-inode"
    os.link(real, original)
    (managed / "config.yaml").symlink_to(real)
    if outcome == "restored":
        _fail_read_back(monkeypatch, inst)
        with pytest.raises(ValueError, match="forced read-back failure"):
            inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
        assert os.path.samefile(real, original) and real.read_bytes() == before
    else:
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
        assert _read(real)["operator"] == {"keep": True} and _read(real)["delegation"]["max_iterations"] == CAP
    assert (managed / "config.yaml").is_symlink() and os.readlink(managed / "config.yaml") == str(real)
    assert sorted(p.name for p in real_dir.iterdir()) == ["config.yaml"]


def test_r3_3_the_replacement_gets_the_prior_acl(box, monkeypatch):
    """The staged file gets the prior file's POSIX ACL before it is published (the ACL xattr is copied)."""
    inst, ctx, _home, managed = box
    _pinned_existing(managed)
    real_list = getattr(os, "listxattr", None)
    copied = []
    monkeypatch.setattr(os, "listxattr", lambda p, *a, **k: (
        [inst._ACL_XATTR] if Path(p).name == "config.yaml" else (real_list(p) if real_list else [])), raising=False)
    monkeypatch.setattr(os, "getxattr", lambda p, name, *a, **k: b"acl-of-" + Path(p).name.encode(), raising=False)
    monkeypatch.setattr(os, "setxattr", lambda p, name, value, *a, **k: copied.append((Path(p).name, name, value)),
                        raising=False)
    inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert copied == [("config.yaml.osh-f64.tmp", inst._ACL_XATTR, b"acl-of-config.yaml")]


def _acl_tool(tool: str, *args: str) -> str:
    """Run the ACL tool (``setfacl`` / ``getfacl``, the acl package). ACL tooling and an ACL-capable filesystem are
    expected here: a missing tool or a nonzero exit FAILS the test with the tool's stderr; it is never a skip."""
    exe = shutil.which(tool)
    if exe is None:
        pytest.fail(f"{tool} is not installed: the POSIX ACL tests need the acl package")
    proc = subprocess.run([exe, *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        pytest.fail(f"{tool} {' '.join(args)} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc.stdout


def _acl_entry(path: Path) -> bool:
    return "user:65534:r--" in _acl_tool("getfacl", "-n", "--omit-header", str(path))


_LINUX_ACLS = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="POSIX ACLs as Linux xattrs")


@_LINUX_ACLS
@pytest.mark.parametrize("outcome", ["written", "restored"])
def test_r3_3_a_real_acl_survives_the_write_and_the_restore(box, monkeypatch, outcome):
    """codex r4 T: the ACL comes from setfacl on a real filesystem; a setfacl failure fails the test (stderr shown)."""
    inst, ctx, _home, managed = box
    path = managed / "config.yaml"
    _pinned_existing(managed)
    _acl_tool("setfacl", "-m", "u:65534:r", str(path))
    assert _acl_entry(path)
    if outcome == "restored":
        _fail_read_back(monkeypatch, inst)
        with pytest.raises(ValueError):
            inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    else:
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert _acl_entry(path)


def test_r3_4_phase_a_refuses_when_no_managed_dir_resolves(tmp_path, monkeypatch):
    """codex r3 LBP4: the full plan writes the managed fragment, so no resolvable managed dir is refused before Phase A
    runs a step (the executor's own refusal would come only in Phase B)."""
    inst, _home, spec_path, ran = _phase_a_box(tmp_path, monkeypatch)
    monkeypatch.delenv("HERMES_MANAGED_DIR", raising=False)
    monkeypatch.setattr(inst, "_managed_dir", lambda: None)
    with pytest.raises(ValueError, match="no managed-config dir resolved"):
        inst.phase_a(str(spec_path), "a" * 40)
    assert ran == []


# --- codex round 4 ----------------------------------------------------------------------------------------------------


def _no_passwd_entry(monkeypatch, uid: int = 4242) -> None:
    import pwd
    real_getpwuid = pwd.getpwuid

    def getpwuid(u):
        if u == uid:
            raise KeyError(f"getpwuid(): uid not found: {u}")
        return real_getpwuid(u)
    monkeypatch.setattr(pwd, "getpwuid", getpwuid)


def _read_as_ok(monkeypatch, inst) -> list:
    """The gateway-user read check is recorded and answers that it read the fragment."""
    calls = []
    monkeypatch.setattr(inst, "_read_as", lambda path, u, g, groups: calls.append((u, g, list(groups))))
    return calls


@pytest.mark.parametrize("step", ["managed_write", "marker_backfill"])
def test_r4_1_a_gateway_uid_with_no_passwd_entry_is_refused(box, monkeypatch, step):
    """codex r4 LBP: the Hermes root is owned by uid 4242, which has no passwd entry. Its gid and groups cannot be
    proven, so no group is guessed (the root's group was used before): the install is refused, the read check never
    runs, and the prior fragment stays (no marker is written)."""
    inst, ctx, home, managed = box
    before = _pinned_existing(managed)
    _stat_as(monkeypatch, home, 4242, 4243)
    _no_passwd_entry(monkeypatch)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    calls = _read_as_ok(monkeypatch, inst)
    with pytest.raises(ValueError, match="uid 4242.*no passwd entry.*cannot be proven"):
        inst._execute_step(inst.Step(_MANAGED_WRITE if step == "managed_write" else "# backfill", step), ctx)
    assert calls == []
    assert (managed / "config.yaml").read_bytes() == before
    assert not (home / inst._FLOOR_MARKER).exists()


def test_r4_1_groups_that_cannot_be_read_are_refused(box, monkeypatch):
    """The passwd entry exists, but the group database cannot be read: the groups are not proven, so refuse."""
    inst, ctx, home, managed = box
    before = _pinned_existing(managed)
    _stat_as(monkeypatch, home, 4242, 4243)
    _gateway_passwd(monkeypatch)

    def no_groups(*_a):
        raise OSError("group database unavailable")
    monkeypatch.setattr(os, "getgrouplist", no_groups, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    calls = _read_as_ok(monkeypatch, inst)
    with pytest.raises(ValueError, match="uid 4242.*groups cannot be proven.*group database unavailable"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert calls == []
    assert (managed / "config.yaml").read_bytes() == before


def test_r4_1_a_proven_gateway_identity_is_the_one_the_read_check_uses(box, monkeypatch):
    """The uid, primary gid and groups come from the passwd and group entries (not the root's group)."""
    inst, ctx, home, managed = box
    _pinned_existing(managed)
    _stat_as(monkeypatch, home, 4242, 9999)
    _gateway_passwd(monkeypatch, 4242, 4243, [4243, 4300])
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    calls = _read_as_ok(monkeypatch, inst)
    inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert calls == [(4242, 4243, [4243, 4300])]


@_LINUX_ACLS
def test_r4_2_an_acl_inherited_from_the_managed_dir_is_not_kept(box, monkeypatch):
    """codex r4 RG: the prior fragment is a plain 0644 file with no ACL; the managed dir has a default ACL that denies
    uid 65534. The staged file inherits that ACL; it is removed and the prior mode is set again, so the published
    fragment is a plain 0644 file and uid 65534 still reads it."""
    inst, ctx, _home, managed = box
    path = managed / "config.yaml"
    _pinned_existing(managed)
    path.chmod(0o644)
    assert inst._ACL_XATTR not in os.listxattr(path)
    _acl_tool("setfacl", "-d", "-m", "u:65534:---", str(managed))
    probe = managed / "probe"
    probe.write_text("x", encoding="utf-8")
    assert inst._ACL_XATTR in os.listxattr(probe), "the dir's default ACL must reach a new file"
    probe.unlink()
    inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert _read(path)["delegation"]["max_iterations"] == CAP
    assert inst._ACL_XATTR not in os.listxattr(path)
    assert path.stat().st_mode & 0o777 == 0o644
    if os.geteuid() == 0:
        assert inst._read_as(path, 65534, 65534, [65534]) is None


def _no_hard_links(monkeypatch) -> None:
    import errno

    def refuse(*_a, **_k):
        raise OSError(errno.EPERM, "Operation not permitted (no hard links here)")
    monkeypatch.setattr(os, "link", refuse)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="renameat2 is Linux")
@pytest.mark.parametrize("outcome", ["written", "restored"])
def test_r4_3_without_hard_links_an_atomic_exchange_keeps_the_prior_inode(box, monkeypatch, tmp_path, outcome):
    """codex r4 RG: the managed filesystem has no hard links. The update stages the new fragment and swaps it in with
    renameat2(RENAME_EXCHANGE), so the prior inode is kept under the backup name: a failed read-back puts that inode
    back, a good one publishes the update; nothing is left behind."""
    inst, ctx, _home, managed = box
    path = managed / "config.yaml"
    before = _pinned_existing(managed)
    path.chmod(0o640)
    original = tmp_path / "original-inode"
    os.link(path, original)
    _no_hard_links(monkeypatch)
    if outcome == "restored":
        _fail_read_back(monkeypatch, inst)
        with pytest.raises(ValueError, match="forced read-back failure"):
            inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
        assert os.path.samefile(path, original) and path.read_bytes() == before
    else:
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
        assert not os.path.samefile(path, original)
        assert _read(path)["delegation"]["max_iterations"] == CAP
    assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in managed.iterdir()) == ["config.yaml"]


@pytest.mark.parametrize("why", ["no renameat2", "the filesystem refuses the exchange"])
def test_r4_3_without_hard_links_or_an_exchange_the_update_is_refused(box, monkeypatch, tmp_path, why):
    """No hard links and no atomic exchange: the update is refused with a clear message, before the file changes."""
    import ctypes
    import errno
    inst, ctx, _home, managed = box
    path = managed / "config.yaml"
    before = _pinned_existing(managed)
    original = tmp_path / "original-inode"
    os.link(path, original)
    _no_hard_links(monkeypatch)
    if why == "no renameat2":
        monkeypatch.setattr(inst, "_renameat2", lambda: None)
    else:
        def refused(*_a):
            ctypes.set_errno(errno.EINVAL)
            return -1
        monkeypatch.setattr(inst, "_renameat2", lambda: refused)
    with pytest.raises(ValueError, match="cannot keep the installed .*no hard link .*no atomic exchange"):
        inst._execute_step(inst.Step(_MANAGED_WRITE, "managed_write"), ctx)
    assert os.path.samefile(path, original) and path.read_bytes() == before
    assert sorted(p.name for p in managed.iterdir()) == ["config.yaml"]


# --- the start-time check: core reads the fragment fail-open, the plugin refuses (codex r1 #1, #2) ------------------


@pytest.fixture
def gate(tmp_path, monkeypatch):
    """A managed dir holding a valid rendered fragment, the lazy-install env switch unset (setenv first, so the
    teardown restores the suite's own value), and ``start``: load the plugin through Hermes' PluginManager with
    HERMES_MANAGED_DIR at that dir, so register() runs the start-time check."""
    from hermes_cli.managed_scope import invalidate_managed_cache
    managed = tmp_path / "managed-dir"
    managed.mkdir()
    (managed / "config.yaml").write_text(yaml.safe_dump(_rendered_fragment()), encoding="utf-8")
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "0")
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS")
    invalidate_managed_cache()

    def start():
        invalidate_managed_cache()
        return _load_with_manager(tmp_path, monkeypatch, managed_dir=managed)[0]

    yield managed, start
    invalidate_managed_cache()


_NOT_HOLDING = "managed floor (safety pins, approval keys, role map) does not hold"


def _start_errors(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and _NOT_HOLDING in r.getMessage()]


def _assert_no_veto(manager) -> None:
    """The fleet keeps one pre_tool_call veto (nv-fleet-gates, AC-FLEET-F62-3) and this plugin routes nothing
    (AC-RT-F02-4): the start-time check adds no hook."""
    hooks = manager._plugins[PLUGIN_KEY].hooks_registered
    assert "pre_tool_call" not in hooks and "pre_gateway_dispatch" not in hooks, hooks


@pytest.mark.parametrize("fragment", ["valid", "absent"])
def test_a_readable_fragment_or_no_fragment_starts_clean(gate, caplog, fragment):
    managed, start = gate
    if fragment == "absent":
        (managed / "config.yaml").unlink()
    caplog.set_level(logging.ERROR)
    manager = start()
    assert _start_errors(caplog) == []
    assert "HERMES_DISABLE_LAZY_INSTALLS" not in os.environ
    _assert_no_veto(manager)


def _assert_refused(module, why: str, tmp_path: Path) -> None:
    """Every on-demand install is off in this process (the fragment's pin holds without the fragment), and
    onboarding refuses before it reads the spec."""
    assert os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") == "1"
    from hermes_cli.default_plugins import fetch_policy
    from pm.install import lazy_installs_allowed
    assert lazy_installs_allowed() is False
    assert fetch_policy(tmp_path) == "denied"
    got = module._run_onboard(str(tmp_path / "never-read.yaml"))
    assert got["ok"] is False and why in got["error"], got


@pytest.mark.parametrize(("raw", "why"), [(b"security: [unclosed\n", "cannot be read or parsed"),
                                          (b"- a\n- list\n", "is not a mapping")])
def test_a_malformed_fragment_is_refused_at_start(gate, caplog, tmp_path, raw, why):
    """codex r1 #2: a malformed fragment never starts the fleet; the plugin refuses at start. v0.23.6 core
    ignores a non-mapping fragment and the plugin names it; v1.0.0 core raises "the top level must be a mapping"
    and the plugin reports that it cannot read the fragment. Either way it refuses."""
    managed, start = gate
    (managed / "config.yaml").write_bytes(raw)
    caplog.set_level(logging.ERROR)
    manager = start()
    errors = _start_errors(caplog)
    if why == "is not a mapping" and not any(why in m for m in errors):
        why = "must be a mapping"  # the v1.0.0 core reader's own words, inside the plugin's refusal
    assert any(why in m for m in errors), caplog.text
    _assert_no_veto(manager)
    _assert_refused(manager._plugins[PLUGIN_KEY].module, why, tmp_path)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a non-root POSIX user")
def test_a_fragment_the_runtime_user_cannot_read_is_refused_at_start(gate, caplog, tmp_path):
    """codex r1 #2: a root-owned 0600 fragment reads as absent in core; here the runtime user cannot read it."""
    managed, start = gate
    (managed / "config.yaml").chmod(0)
    try:
        caplog.set_level(logging.ERROR)
        manager = start()
        assert any("cannot be read or parsed" in m for m in _start_errors(caplog)), caplog.text
        _assert_refused(manager._plugins[PLUGIN_KEY].module, "cannot be read or parsed", tmp_path)
    finally:
        (managed / "config.yaml").chmod(0o600)


def test_a_config_backend_that_ignores_the_fragment_is_refused(gate, monkeypatch, tmp_path):
    """codex r1 #1: under Remote Config core reads the managed scope as empty; the plugin refuses. The check is the
    one register() runs, called directly: plugin discovery itself reads config, which an unconfigured Remote Config
    backend refuses."""
    _managed, start = gate
    module = start()._plugins[PLUGIN_KEY].module
    _remote_backend(monkeypatch)
    try:
        message = module._managed_floor_refusal()
        assert message and _NOT_HOLDING in message and "does not apply the managed fragment" in message, message
        _assert_refused(module, "does not apply the managed fragment", tmp_path)
    finally:
        from plugins.config_backends import remote
        remote._reset_for_tests()


@pytest.mark.parametrize("hostile", [{"security": {"allow_lazy_installs": True}, "delegation": {"max_iterations": 100000}},
                                     {"security": {}, "delegation": {}},
                                     {"delegation": {"max_iterations": "250"}}])
def test_r2_2_a_readable_fleet_fragment_without_the_pins_is_refused_at_start(gate, caplog, tmp_path, hostile):
    """codex r2 #2: the fragment keeps the fleet role map but lifts (or drops, or retypes) the pins. Start and onboard
    refuse it."""
    managed, start = gate
    frag = _rendered_fragment()
    for key, value in hostile.items():
        frag[key] = value
    (managed / "config.yaml").write_text(yaml.safe_dump(frag), encoding="utf-8")
    caplog.set_level(logging.ERROR)
    manager = start()
    assert any("does not pin" in m for m in _start_errors(caplog)), caplog.text
    _assert_refused(manager._plugins[PLUGIN_KEY].module, "does not pin", tmp_path)


@pytest.mark.parametrize("state", ["deleted", "truncated"])
def test_r2_2_an_installed_fleet_whose_fragment_is_gone_is_refused_at_start(gate, caplog, tmp_path, state):
    """codex r2 #2: the install's marker in the Hermes root says the fleet floor was installed; a deleted or truncated
    fragment then refuses (core would read it as no fragment)."""
    managed, start = gate
    home = tmp_path / "hermes-home"
    home.mkdir(parents=True, exist_ok=True)
    (home / ".nv-fleet-managed-floor").write_text(json.dumps({"managed_config": str(managed / "config.yaml")}),
                                                  encoding="utf-8")
    if state == "deleted":
        (managed / "config.yaml").unlink()
        why = "fleet's managed fragment is expected"
    else:
        (managed / "config.yaml").write_text("", encoding="utf-8")
        why = "does not pin"
    caplog.set_level(logging.ERROR)
    manager = start()
    assert any(why in m for m in _start_errors(caplog)), caplog.text
    _assert_refused(manager._plugins[PLUGIN_KEY].module, why, tmp_path)


def test_r2_2_a_fragment_that_names_no_fleet_needs_no_pins(gate, caplog):
    """An operator's own managed fragment (no fleet role map, no marker) is not the fleet's: it starts clean."""
    managed, start = gate
    (managed / "config.yaml").write_text(yaml.safe_dump({"display": {"compact": True}}), encoding="utf-8")
    caplog.set_level(logging.ERROR)
    start()
    assert _start_errors(caplog) == []
    assert "HERMES_DISABLE_LAZY_INSTALLS" not in os.environ


def test_the_floor_marker_and_pins_are_one_contract_across_the_plugins(tmp_path, monkeypatch):
    """compose, its installer and nv-fleet-gates load apart, so each states the marker name and the pins; they agree."""
    import ast
    import importlib.util
    compose_mod = _compose_of(_load(tmp_path, monkeypatch))
    gates_path = ROOT / "plugins" / "nv-fleet-gates" / "__init__.py"
    gates = {node.targets[0].id: ast.literal_eval(node.value)
             for node in ast.parse(gates_path.read_text(encoding="utf-8")).body
             if isinstance(node, ast.Assign) and len(node.targets) == 1
             and isinstance(node.targets[0], ast.Name) and node.targets[0].id in ("_FLOOR_MARKER", "_SAFETY_PINS")}
    assert gates["_FLOOR_MARKER"] == compose_mod.MANAGED_FLOOR_MARKER
    assert gates["_SAFETY_PINS"] == compose_mod._SAFETY_PINS_MANAGED
    assert _installer()._FLOOR_MARKER == compose_mod.MANAGED_FLOOR_MARKER
    assert importlib.util.find_spec("hermes_constants") is not None
