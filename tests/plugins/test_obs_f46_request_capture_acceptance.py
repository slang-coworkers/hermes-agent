"""Behavior-contract acceptance tests for OBS-F46 — raw request/response capture.

OBS-F46 governs Hermes's built-in raw request capture (``HERMES_DUMP_REQUESTS``,
read process-global via ``env_var_enabled`` -> ``os.getenv``) across the fleet
through the nv-coworker-compose plugin. Capture is OFF by default (a dump holds
conversation content): the render documents ``false``, install writes nothing and
removes the exact line earlier installers wrote; only the operator's explicit
per-run ``hermes onboard coworker ... --capture-requests`` writes ``true``. Because the toggle is read from
``os.environ`` and a profile's ``.env`` reaches ``os.environ`` only for
separately-spawned ``hermes -p <bot> chat`` processes (kanban workers, cron
bot-chat) — the in-process multiplex path isolates a secondary profile's ``.env``
in a secret scope — activation has two surfaces:

  1. Each coworker profile's ACTIVE ``.env`` — the file loaded into ``os.environ``
     at ``hermes -p <bot>`` startup — which the plugin idempotently upserts at
     install.
  2. The gateway PROCESS env (launch/DEFAULT active ``.env``, service-unit env, or
     managed ``/etc/hermes/.env``) — an operator/runbook step for gateway-served
     turns.

The rendered ``.env.template`` is renamed to the inert ``.env.EXAMPLE`` on install
and is never loaded, so it is the documented default only; the active-``.env``
upsert is the activation. These tests load the plugin from an isolated
``HERMES_HOME`` through the real discovery path (``HERMES_BUNDLED_PLUGINS`` at an
empty dir) and drive the plugin's render/install seams plus the runbook page and
the active-``.env`` -> ``os.environ`` mechanism. Values (``HERMES_DUMP_REQUESTS``,
``true``) are the requirement's, not read from the plugin, keeping the test
non-circular.
"""

from pathlib import Path
import os
import re
import shutil
import stat

import hermes_yaml as yaml

from hermes_cli.plugins import PluginManager
from hermes_cli.env_loader import load_hermes_dotenv

PLUGIN_KEY = "nv-coworker-compose"
REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SRC = REPO_ROOT / "plugins" / PLUGIN_KEY
FIXTURE_DIR = Path(__file__).parent / "fixtures" / "obs-f46"
SPEC = FIXTURE_DIR / "coworker-types.yaml"

CAPTURE_KEY = "HERMES_DUMP_REQUESTS"
CAPTURE_VALUE = "true"
CAPTURE_OFF = "false"
# An environment variable is never an opt-in (it can be inherited); a stale export of
# this name must change nothing.
LEGACY_ENV = "NV_COWORKER_REQUEST_CAPTURE"

# The fleet raw-request-capture runbook (the gateway-process-env mechanism cannot
# be rendered into a profile, so it is documented here).
RUNBOOK_PATH = REPO_ROOT / "apps" / "docs" / "content" / "en" / "user-guide" / "fleet-raw-request-capture.md"

# One assignment per line, honoring leading whitespace, an ``export`` prefix
# separated by any whitespace, and whitespace around ``=``. len() is the
# assignment COUNT, so a canonical writer must yield exactly one.
_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def _dig(mapping, dotted):
    node = mapping
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return (False, None)
        node = node[key]
    return (True, node)


def _write_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    plugins_dir = home / "plugins"
    plugins_dir.mkdir(parents=True)
    shutil.copytree(PLUGIN_SRC, plugins_dir / PLUGIN_KEY)
    (home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": [PLUGIN_KEY]}}),
        encoding="utf-8",
    )
    empty_bundled = tmp_path / "bundled-plugins"
    empty_bundled.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    return home


def _load(tmp_path, monkeypatch):
    _write_home(tmp_path, monkeypatch)
    manager = PluginManager()
    manager.discover_and_load()
    loaded = manager._plugins[PLUGIN_KEY]
    assert loaded.enabled is True
    assert loaded.error is None
    assert loaded.module is not None
    return manager, loaded


def _render(loaded, spec, out_root):
    return loaded.module.compose(str(spec), str(out_root))


def _raw_config(profile_dir):
    return yaml.safe_load((Path(profile_dir) / "config.yaml").read_text(encoding="utf-8"))


def _default_profile_name(rendered):
    for name, profile_dir in rendered.items():
        found, val = _dig(_raw_config(profile_dir), "gateway.multiplex_profiles")
        if found and val is True:
            return name
    raise AssertionError("no rendered profile carries gateway.multiplex_profiles: true")


def _env_assignments(path, key):
    values = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ASSIGN_RE.match(raw)
        if match and match.group(1) == key:
            values.append(match.group(2).strip().strip('"').strip("'"))
    return values


def test_ac_obs_f46_1(tmp_path, monkeypatch):
    """AC-OBS-F46-1: The compose render writes exactly one HERMES_DUMP_REQUESTS=false
    line into the .env.template of every rendered profile — the DEFAULT (multiplexer)
    profile and every coworker — so the distribution's documented env default is
    capture OFF (a copied .env.EXAMPLE never turns it on). Asserted on the RAW rendered
    .env.template, parsed as dotenv."""
    _, loaded = _load(tmp_path, monkeypatch)
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworkers = [n for n in rendered if n != default_name]
    assert coworkers, "fixture must render at least one coworker profile"
    for name, profile_dir in rendered.items():
        template = Path(profile_dir) / ".env.template"
        assert template.is_file(), f"{name}: .env.template not rendered"
        values = _env_assignments(template, CAPTURE_KEY)
        assert values == [CAPTURE_OFF], (
            f"{name}: .env.template must carry exactly one {CAPTURE_KEY}={CAPTURE_OFF}, "
            f"got {values!r}"
        )


def test_ac_obs_f46_2(tmp_path, monkeypatch):
    """AC-OBS-F46-2: Installing a coworker profile leaves raw request capture OFF unless the
    operator opted in: by default install writes no capture value into the profile's ACTIVE
    .env (the file a spawned `hermes -p <bot> chat` loads into os.environ) and removes the
    exact HERMES_DUMP_REQUESTS=true line earlier installers wrote; with the explicit opt-in it
    idempotently sets exactly one HERMES_DUMP_REQUESTS=true — inserting it when absent,
    collapsing/overriding any prior conflicting assignments, preserving unrelated entries and
    the file mode, stable across repeated application. Neither path mutates the calling
    process's os.environ, and an inherited environment variable never opts the installer in
    (capture a launch environment sets on purpose is the operator's own, see the runbook)."""
    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    monkeypatch.setenv(LEGACY_ENV, "1")  # inherited state must never opt in

    def apply_capture_env(home):
        module.apply_capture_env(home, enable=True)

    # A caller-process sentinel captured BEFORE any apply: enabling a profile's .env
    # must never mutate the calling process's os.environ (save_env_value would; the
    # plugin-local writer must not). Capturing up front catches a first-call mutation.
    monkeypatch.setenv(CAPTURE_KEY, "caller-sentinel")
    caller_env_before = os.environ[CAPTURE_KEY]

    home_insert = tmp_path / "prof-insert"
    home_insert.mkdir()
    apply_capture_env(str(home_insert))
    assert _env_assignments(home_insert / ".env", CAPTURE_KEY) == [CAPTURE_VALUE]
    assert os.environ.get(CAPTURE_KEY) == caller_env_before

    # Hostile pre-seed spans the assignment forms the writer must collapse to one:
    # leading whitespace, a tab-separated `export`, and spaces around `=`.
    home_hostile = tmp_path / "prof-hostile"
    home_hostile.mkdir()
    hostile_env = home_hostile / ".env"
    hostile_env.write_text(
        "  HERMES_DUMP_REQUESTS=false\n"
        "\texport\tHERMES_DUMP_REQUESTS = 0\n"
        "KEEP_ME=sentinel\n",
        encoding="utf-8",
    )
    hostile_env.chmod(0o640)  # distinct from tempfile's 0o600 default on POSIX
    mode_before = stat.S_IMODE(hostile_env.stat().st_mode)  # platform-representable observed mode
    apply_capture_env(str(home_hostile))
    assert _env_assignments(hostile_env, CAPTURE_KEY) == [CAPTURE_VALUE], (
        "hostile .env: writer must collapse prior assignments to exactly one true"
    )
    assert _env_assignments(hostile_env, "KEEP_ME") == ["sentinel"], (
        "writer must preserve unrelated entries"
    )
    # Preserve the mode the platform actually stored (on POSIX an atomic tempfile
    # replace that drops the original mode surfaces here; portable to the Windows lane).
    assert stat.S_IMODE(hostile_env.stat().st_mode) == mode_before, "writer must preserve file mode"
    assert os.environ.get(CAPTURE_KEY) == caller_env_before

    # A second application must be byte-for-byte stable, not merely semantically equal.
    bytes_after_first = hostile_env.read_bytes()
    apply_capture_env(str(home_hostile))
    assert hostile_env.read_bytes() == bytes_after_first
    assert os.environ.get(CAPTURE_KEY) == caller_env_before

    # _install (install_distribution + the upsert) returns the installed home; this
    # proves install wires apply_capture_env without leaking to the caller's os.environ.
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworker = next(n for n in rendered if n != default_name)
    installed_home = Path(loaded.module._install(str(rendered[coworker]), coworker))
    env = installed_home / ".env"
    assert not env.exists() or _env_assignments(env, CAPTURE_KEY) == [], (
        f"installed coworker {coworker}: the default install must not write {CAPTURE_KEY}"
    )
    assert os.environ.get(CAPTURE_KEY) == caller_env_before

    installed_home = Path(loaded.module._install(str(rendered[coworker]), coworker, capture=True))
    assert _env_assignments(installed_home / ".env", CAPTURE_KEY) == [CAPTURE_VALUE], (
        f"installed coworker {coworker}: the explicit opt-in must set {CAPTURE_KEY}={CAPTURE_VALUE}"
    )
    assert os.environ.get(CAPTURE_KEY) == caller_env_before

    # Re-installing without the opt-in turns it OFF again (the canonical line is the one
    # earlier installers wrote, so it is removed); unrelated entries survive.
    (installed_home / ".env").write_text(
        (installed_home / ".env").read_text(encoding="utf-8") + "KEEP_AFTER=1\n", encoding="utf-8")
    installed_home = Path(loaded.module._install(str(rendered[coworker]), coworker))
    assert _env_assignments(installed_home / ".env", CAPTURE_KEY) == []
    assert _env_assignments(installed_home / ".env", "KEEP_AFTER") == ["1"]
    assert os.environ.get(CAPTURE_KEY) == caller_env_before


def test_obs_f46_opt_in_is_the_per_run_cli_flag_only(tmp_path, monkeypatch):
    """Only the parsed `hermes onboard coworker --capture-requests` flag reaches _run_onboard
    with capture on: caller-supplied settings to onboard_coworker (the importable entry point,
    the gateway tool) never do, whatever they say. Neither do the gateway tool's own handler
    nor the /onboard-coworker slash command, whatever their arguments carry."""
    import argparse
    import asyncio
    from importlib import import_module

    import pytest

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    seen = []
    monkeypatch.setattr(module, "_run_onboard", lambda spec, **kw: seen.append(kw.get("capture_requests", False)) or {"ok": True})
    monkeypatch.setattr(module, "_gateway_preflight", lambda url: (True, ""))
    monkeypatch.setattr(module, "_close_standalone", lambda token: None)
    monkeypatch.setenv(LEGACY_ENV, "1")
    url = "ws://127.0.0.1:1/api/ws?token=x"

    module.onboard_coworker(str(SPEC), settings={"in_process": True, "capture_requests": True})
    module.onboard_coworker(str(SPEC), settings={"gateway_url": url, "capture_requests": True})
    assert '"ok": true' in module._tool_onboard_coworker({"spec": str(SPEC), "capture_requests": True})
    assert '"ok": true' in asyncio.run(module._slash_onboard_coworker(f"{SPEC} {url} --capture-requests"))
    cli = import_module(module.__name__ + ".cli")
    root = argparse.ArgumentParser()
    cli.setup_onboard(root)
    module._cli_onboard(root.parse_args(["coworker", str(SPEC), "--gateway-url", url]))
    module._cli_onboard(root.parse_args(["coworker", str(SPEC), "--gateway-url", url, "--capture-requests"]))
    assert seen == [False, False, False, False, False, True]
    for abbreviated in ("--capture", "--capture-req"):  # only the full flag opts in
        with pytest.raises(SystemExit):
            root.parse_args(["coworker", str(SPEC), "--gateway-url", url, abbreviated])


def test_obs_f46_opt_in_refuses_aliased_env_files_before_install(tmp_path, monkeypatch):
    """A symlinked or hard-linked .env belongs to another scope: the opt-in refuses to replace
    it, before anything is installed, leaving the link and the shared file as they are."""
    import os
    import pytest
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworker = next(n for n in rendered if n != default_name)
    shared = tmp_path / "shared.env"
    shared.write_text("TOKEN_REF=x\n", encoding="utf-8")
    home = Path(get_profile_dir(coworker))
    home.mkdir(parents=True)
    for link in (lambda: (home / ".env").symlink_to(shared), lambda: os.link(shared, home / ".env")):
        link()
        with pytest.raises(module.CaptureEnvManagedError):
            module._install(str(rendered[coworker]), coworker, capture=True)
        assert shared.read_text(encoding="utf-8") == "TOKEN_REF=x\n"
        assert not (home / "config.yaml").exists()
        (home / ".env").unlink()


def test_obs_f46_opt_in_policy_runs_before_install(tmp_path, monkeypatch):
    """The opt-in's checks run BEFORE install_distribution: an active .env Hermes does not load
    (UTF-32) refuses the opt-in with the profile untouched; the default leaves such a file alone
    and installs."""
    import codecs
    import pytest
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworker = next(n for n in rendered if n != default_name)
    home = Path(get_profile_dir(coworker))
    home.mkdir(parents=True, exist_ok=True)
    body = codecs.BOM_UTF32_LE + f"{CAPTURE_KEY}=false\n".encode("utf-32-le")
    (home / ".env").write_bytes(body)

    with pytest.raises(module.CaptureEnvManagedError):
        module._install(str(rendered[coworker]), coworker, capture=True)
    assert (home / ".env").read_bytes() == body
    assert not (home / "config.yaml").exists(), "install_distribution must not run after a refused preflight"

    module._install(str(rendered[coworker]), coworker)
    assert (home / ".env").read_bytes() == body
    assert (home / "config.yaml").exists()


def test_ac_obs_f46_3(tmp_path, monkeypatch):
    """AC-OBS-F46-3: The fleet raw-request-capture runbook states capture is OFF by
    default with the explicit onboarding opt-in, and documents the gateway
    PROCESS-env activation (launch/DEFAULT active .env, service-unit Environment=,
    launchd EnvironmentVariables, or managed /etc/hermes/.env), the secret-scope
    reason a secondary profile's .env cannot enable gateway-served capture, the
    restart requirement, and the retention dependency (sessions.auto_prune: false,
    MEM-F44) — and that documented active-.env -> os.environ mechanism is proven
    behaviorally, so the criterion is not prose-only."""
    assert RUNBOOK_PATH.is_file(), f"runbook page absent: {RUNBOOK_PATH}"
    norm = RUNBOOK_PATH.read_text(encoding="utf-8").replace("`", "").lower()
    required = [
        "capture is off by default",     # the default the installer and the render keep
        "--capture-requests",            # the explicit per-run onboarding opt-in
        "hermes_dump_requests=true",
        "launch/default",                # disambiguated from the "launchd" substring
        "active .env",
        "environment=",
        "environmentvariables",
        "/etc/hermes/.env",
        "secondary",
        "secret scope",                  # why a secondary profile's .env cannot enable it
        "restart",
        "sessions.auto_prune: false",    # the sessions key, not checkpoints.auto_prune
        "mem-f44",                       # ...which owns that retention key
    ]
    missing = [needle for needle in required if needle not in norm]
    assert not missing, f"runbook missing required operational facts: {missing}"

    # Proves the runbook's primary mechanism is real: an active .env carrying the
    # toggle reaches os.environ on load (the path the gateway launch and every
    # `hermes -p <bot>` process take).
    home = tmp_path / "mech-home"
    home.mkdir()
    (home / ".env").write_text(f"{CAPTURE_KEY}={CAPTURE_VALUE}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    prior = os.environ.get(CAPTURE_KEY)
    try:
        load_hermes_dotenv(hermes_home=str(home), load_external_secrets=False)
        assert os.environ.get(CAPTURE_KEY) == CAPTURE_VALUE, (
            "an active .env carrying the toggle must place it into os.environ"
        )
    finally:
        if prior is None:
            os.environ.pop(CAPTURE_KEY, None)
        else:
            os.environ[CAPTURE_KEY] = prior


def _stub_gateway(module, monkeypatch):
    """Stub only the gateway I/O of onboarding (preflight, RPCs, Bot-Mode metadata, bot chat,
    fleet activation); render, install and the capture step run for real. Returns the list of
    profiles whose metadata onboarding configured."""
    meta = []
    monkeypatch.setattr(module, "_gateway_preflight", lambda url: (True, ""))
    monkeypatch.setattr(module, "_close_standalone", lambda token: None)
    monkeypatch.setattr(module, "_profile_revisions", dict)
    monkeypatch.setattr(module, "_configure_bot_meta", lambda name, ui, rev: meta.append(name) or True)
    monkeypatch.setattr(module, "_ensure_canonical_bot_chat", lambda name: True)
    monkeypatch.setattr(module, "_dispatch_rpc", lambda method, params: {"exists": True})
    monkeypatch.setattr(module, "_room_exists", lambda state: True)
    monkeypatch.setattr(module, "activate_shared_learnings", lambda **kw: None)
    monkeypatch.setattr(module, "park_non_fleet_profiles", lambda names: None)
    monkeypatch.setattr(module, "_resume_onboarded_cron", lambda new_jobs: {})
    return meta


def test_obs_f46_cli_flag_reaches_the_installed_env(tmp_path, monkeypatch):
    """End to end through the parsed CLI, _cli_onboard, _run_onboard, _install and the real
    install_distribution (gateway I/O stubbed): every coworker's installed active .env gets
    HERMES_DUMP_REQUESTS=true only with --capture-requests, and a run without it turns it off."""
    import argparse
    from importlib import import_module
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    _stub_gateway(module, monkeypatch)
    types = list((yaml.safe_load(SPEC.read_text(encoding="utf-8")) or {}).get("types") or {})
    assert types
    cli = import_module(module.__name__ + ".cli")
    root = argparse.ArgumentParser()
    cli.setup_onboard(root)
    base = ["coworker", str(SPEC), "--gateway-url", "ws://127.0.0.1:1/api/ws?token=x"]

    def capture_values():
        values = {}
        for name in types:
            env = Path(get_profile_dir(name)) / ".env"
            values[name] = _env_assignments(env, CAPTURE_KEY) if env.exists() else []
        return values

    assert module._cli_onboard(root.parse_args(base)) == 0
    assert all((Path(get_profile_dir(name)) / "config.yaml").exists() for name in types)
    assert capture_values() == {name: [] for name in types}
    assert module._cli_onboard(root.parse_args([*base, "--capture-requests"])) == 0
    assert capture_values() == {name: [CAPTURE_VALUE] for name in types}
    assert module._cli_onboard(root.parse_args(base)) == 0
    assert capture_values() == {name: [] for name in types}


def test_obs_f46_opt_in_write_failure_is_a_warning_on_an_installed_profile(tmp_path, monkeypatch):
    """The opt-in's write follows the install. If it fails (e.g. a bind-mounted .env answers
    EBUSY), _install raises CaptureWriteError with the profile installed and its .env unchanged,
    and onboarding configures every profile and reports the failure as a capture warning."""
    import errno
    import pytest
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworker = next(n for n in rendered if n != default_name)

    def busy(*_a, **_k):
        raise OSError(errno.EBUSY, "Device or resource busy")
    monkeypatch.setattr(module, "_upsert_env_var", busy)
    monkeypatch.setattr(module, "_atomic_rewrite_preserving", busy)
    with pytest.raises(module.CaptureWriteError):
        module._install(str(rendered[coworker]), coworker, capture=True)
    home = Path(get_profile_dir(coworker))
    assert (home / "config.yaml").exists(), "the profile is installed before the capture write"
    assert not (home / ".env").exists()

    meta = _stub_gateway(module, monkeypatch)
    types = list((yaml.safe_load(SPEC.read_text(encoding="utf-8")) or {}).get("types") or {})
    result = module._run_onboard(str(SPEC), capture_requests=True)
    assert result["ok"] is True, result
    assert sorted(meta) == sorted(types)
    warnings = result.get("capture_warnings", [])
    assert sorted(w.split(":", 1)[0] for w in warnings) == sorted(f"capture {name}" for name in types)
    assert not any("stays off" in w for w in warnings)
    assert all(not (Path(get_profile_dir(name)) / ".env").exists() for name in types)


def test_obs_f46_managed_pin_published_during_install_is_a_warning(tmp_path, monkeypatch):
    """The opt-in decides managed policy inside core's .env lock, after the install. A falsy pin
    published meanwhile refuses the write: the profile stays installed, its .env unchanged, and
    _install raises CaptureWriteError (a warning for onboarding)."""
    import contextlib
    import pytest
    from hermes_cli import config, managed_scope
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworker = next(n for n in rendered if n != default_name)
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_text("OTHER=1\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()

    @contextlib.contextmanager
    def lock(path):
        (managed / ".env").write_text(f"{CAPTURE_KEY}=false\n", encoding="utf-8")
        managed_scope.invalidate_managed_cache()
        yield
    monkeypatch.setattr(config, "_env_write_lock", lock)
    with pytest.raises(module.CaptureWriteError, match="managed off"):
        module._install(str(rendered[coworker]), coworker, capture=True)
    home = Path(get_profile_dir(coworker))
    assert (home / "config.yaml").exists()
    assert not (home / ".env").exists()


def test_obs_f46_default_refuses_a_hard_linked_env_that_holds_the_line(tmp_path, monkeypatch):
    """A hard-linked .env that still holds the line earlier installers wrote keeps capture on and
    cannot be rewritten without splitting the link: the default install refuses before anything
    is installed and leaves both names as they are."""
    import os
    import pytest
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    rendered = _render(loaded, SPEC, tmp_path / "out")
    default_name = _default_profile_name(rendered)
    coworker = next(n for n in rendered if n != default_name)
    home = Path(get_profile_dir(coworker))
    home.mkdir(parents=True)
    backup = tmp_path / "backup.env"
    body = f"KEEP=1\n{CAPTURE_KEY}={CAPTURE_VALUE}\n"
    backup.write_text(body, encoding="utf-8")
    os.link(backup, home / ".env")
    with pytest.raises(module.CaptureEnvManagedError, match="hard-linked"):
        module._install(str(rendered[coworker]), coworker)
    assert backup.read_text(encoding="utf-8") == body and os.stat(backup).st_nlink == 2
    assert not (home / "config.yaml").exists(), "install_distribution must not run after a refused preflight"


def test_obs_f46_failed_install_skips_that_types_metadata(tmp_path, monkeypatch):
    """A refused install changed nothing, so onboarding does not configure that type's
    Bot-Mode metadata or bot chat either."""
    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    types = list((yaml.safe_load(SPEC.read_text(encoding="utf-8")) or {}).get("types") or {})
    assert types
    failing = types[0]

    def fake_install(rendered_dir, name, **kw):
        assert kw == {}, "the default passes no capture flag"
        if name == failing:
            raise module.CaptureEnvManagedError("refused")
        return str(tmp_path / "homes" / name)
    meta, chats = [], []
    monkeypatch.setattr(module, "_install", fake_install)
    monkeypatch.setattr(module, "_profile_cron_jobs", lambda home: {})
    monkeypatch.setattr(module, "_shipped_cron_jobs", lambda d: {})
    monkeypatch.setattr(module, "_profile_revisions", dict)
    monkeypatch.setattr(module, "_configure_bot_meta", lambda name, ui, rev: meta.append(name) or True)
    monkeypatch.setattr(module, "_ensure_canonical_bot_chat", lambda name: chats.append(name) or True)
    monkeypatch.setattr(module, "_dispatch_rpc", lambda method, params: {"exists": True})
    monkeypatch.setattr(module, "_room_exists", lambda state: True)
    result = module._run_onboard(str(SPEC))
    assert result["ok"] is False
    assert failing not in meta and failing not in chats
    assert set(meta) == set(types) - {failing}


def test_obs_f46_post_install_capture_failure_finishes_onboarding(tmp_path, monkeypatch):
    """A failed opt-in write after a successful install is a warning: the profile is installed,
    its metadata and bot chat are configured, and the result carries the capture warning."""
    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    types = list((yaml.safe_load(SPEC.read_text(encoding="utf-8")) or {}).get("types") or {})
    first = types[0]

    def fake_install(rendered_dir, name, **kw):
        assert kw == {"capture": True}, "the opt-in reaches every install"
        if name == first:
            raise module.CaptureWriteError("cannot write .env; the file is unchanged")
        return str(tmp_path / "homes" / name)
    meta = []
    monkeypatch.setattr(module, "_install", fake_install)
    monkeypatch.setattr(module, "_profile_cron_jobs", lambda home: {})
    monkeypatch.setattr(module, "_shipped_cron_jobs", lambda d: {})
    monkeypatch.setattr(module, "_profile_revisions", dict)
    monkeypatch.setattr(module, "_configure_bot_meta", lambda name, ui, rev: meta.append(name) or True)
    monkeypatch.setattr(module, "_ensure_canonical_bot_chat", lambda name: True)
    monkeypatch.setattr(module, "_dispatch_rpc", lambda method, params: {"exists": True})
    monkeypatch.setattr(module, "_room_exists", lambda state: True)
    monkeypatch.setattr(module, "activate_shared_learnings", lambda **kw: None)
    monkeypatch.setattr(module, "park_non_fleet_profiles", lambda names: None)
    result = module._run_onboard(str(SPEC), capture_requests=True)
    assert first in meta
    assert any(first in w for w in result.get("capture_warnings", []))
    assert not any(e.startswith(f"install {first}") for e in result.get("warnings", []) if not e.startswith("capture "))



def test_obs_f46_a_managed_refusal_also_refuses_the_capture_opt_in(tmp_path, monkeypatch, capsys):
    """The fail-closed managed-fragment check runs first in onboarding, in capture mode too: with a
    refusing managed policy, `_run_onboard(..., capture_requests=True)` returns ok=False with the
    "managed fragment:" error and installs nothing, and the parsed `--capture-requests` CLI path
    reports that refusal as JSON with exit 1 (no KeyError on capture-only keys, no crash)."""
    import argparse
    import json
    from importlib import import_module
    from hermes_cli.profiles import get_profile_dir

    _, loaded = _load(tmp_path, monkeypatch)
    module = loaded.module
    _stub_gateway(module, monkeypatch)
    why = "the managed config.yaml cannot be read or parsed"
    monkeypatch.setattr(module, "managed_policy_refusal", lambda **_kw: why)
    touched = []
    monkeypatch.setattr(module, "load_spec", lambda spec: touched.append(("load_spec", spec)) or {})
    monkeypatch.setattr(module, "_install", lambda *a, **k: touched.append(("install", a, k)))
    types = list((yaml.safe_load(SPEC.read_text(encoding="utf-8")) or {}).get("types") or {})
    assert types

    result = module._run_onboard(str(SPEC), capture_requests=True)
    assert result["ok"] is False, result
    assert result["error"] == f"managed fragment: {why}"
    assert "capture_warnings" not in result
    assert touched == []

    cli = import_module(module.__name__ + ".cli")
    root = argparse.ArgumentParser()
    cli.setup_onboard(root)
    capsys.readouterr()
    args = root.parse_args(["coworker", str(SPEC), "--gateway-url", "ws://127.0.0.1:1/api/ws?token=x",
                            "--capture-requests"])
    assert module._cli_onboard(args) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is False and printed["error"] == f"managed fragment: {why}", printed
    assert touched == []
    assert all(not (Path(get_profile_dir(name)) / ".env").exists() for name in types)
    assert all(not (Path(get_profile_dir(name)) / "config.yaml").exists() for name in types)
