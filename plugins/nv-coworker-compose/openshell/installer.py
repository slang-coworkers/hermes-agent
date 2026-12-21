# health: allow FILE_LINES -- the installer is loaded standalone by file path (inside the sandbox, by install-into-sandbox.sh and the tests), so its helpers cannot live in sibling modules it imports relatively
"""Two-phase OpenShell fleet installer — a pure, state-aware planner plus its executor.

Targets an EXISTING Hermes sandbox: the default profile is edited in place (never
reinstalled), the substrate is flipped to ``openshell``, and repeated runs are
idempotent. Both the ``--dry-run`` transcript and the real run are produced from
``build_plan`` and executed step-for-step, so they cannot diverge.

Pure planner surface (no side effects):
  - ``build_plan(home_state, spec_path, ref, policy_root=None) -> list[Step]``
  - ``default_config_diff(existing_config, spec, *, backup_present=False)``
  - ``apply_config_diff(config, diff)`` — deep merge, preserves unrelated keys
  - ``managed_config_diff(existing_managed, rendered_managed)`` — deep merge of the FULL
    rendered managed fragment (GOV-F23 approval floor + nv-fleet-gates settings), rendered
    keys winning, unrelated operator keys preserved

``build_plan`` accepts a ``profiles`` list of installed role names with an optional
``profile_digests`` map for drift; a listed role without drift info is present+unchanged.
"""

from __future__ import annotations

import argparse
import contextvars
import copy
import functools
import logging
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _load_yaml_compat():
    # By path, not a relative import: install-into-sandbox.sh runs this file as a script. The helper
    # imports the sandbox Hermes install's ``hermes_yaml``; without it this import fails, naming it.
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "_yaml_compat.py"
    spec = importlib.util.spec_from_file_location("_nv_yaml_compat_installer", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


yaml = _load_yaml_compat()

# Where `hermes plugins install` fetches the fork's plugins from: the spec's top-level `plugin_source`, an
# owner/repo shorthand or a full git URL ending in .git (that keeps the "<repo>.git/plugins/<name>" subdir form
# hermes_cli.plugins_cmd._resolve_git_url understands), for a gateway that cannot reach github.com.
FORK_REPO = "slang-coworkers/hermes-agent"
# The three OSH-owned plugins whose entries/enabled the launch-profile edit owns.
# Outside these, gateway.multiplex_profiles, the OneCLI/trust secrets.* keys and, under
# egress.inference_provider, the rendered route/auth surface (_route_reconcile), the default
# config is left exactly as the operator had it.
_OSH_PLUGINS = ("nv-coworker-compose", "nv-fleet-gates", "podman-onecli")
# OSH-owned managed paths: the veto's role map + the openshell ssh-host anchor.
_FLEET_GATES = "nv-fleet-gates"
# The safety pins compose renders into the managed fragment (compose._SAFETY_PINS_MANAGED;
# a test keeps the two equal). Stated here because collect_home_state reads the home without
# importing compose: a fragment without them is not installed, so a re-run writes them.
_SAFETY_PINS = {"security.allow_lazy_installs": False, "delegation.max_iterations": 250,
                "dashboard.sessions": "legacy", "plugins.auto_update_check_hours": 0, "plugins.auto_apply": False}
# The managed-floor marker the install writes into the Hermes root once the fragment is in force
# (compose.MANAGED_FLOOR_MARKER; a test keeps the names equal). The start check, onboard and the
# nv-fleet-gates delegation check then expect the fragment, so a deleted or truncated one refuses.
_FLOOR_MARKER = ".nv-fleet-managed-floor"
# The render's managed fragment: compose writes it to <out>/managed/config.yaml.
_RENDERED_MANAGED = Path("managed") / "config.yaml"
_BACKUP_SUFFIX = ".osh-f64.bak"
# Plugin snapshots live in a sibling of the scanned plugins dir: a copy inside plugins/ keeps
# its manifest name, so discovery would load it under the same key as the fresh install.
_SNAPSHOT_ROOT = ".osh-f64-backups"
_SIDECAR = ".install-metadata.json"
# Marker recording that the managed config did NOT exist before the install. The §D6
# scan-guard write (step 0.5) creates the managed config in Phase A, so without recording
# the original absence a later phase would snapshot the installer's OWN scan-guard file and
# rollback would "restore" plugins.scan_on_install: false instead of the original absence.
# Rollback deletes the managed config when this marker is present rather than restoring a .bak.
_ABSENT_SUFFIX = ".osh-f64.absent"
# Names this install parked (one per line, at the home root): rollback unparks exactly these.
_PARKED_RECORD = "gateway.osh-f64.parked"
SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")
# openshell 0.0.72 SGR-colours its tables and digests even when piped; every parsed or persisted read strips them.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# Lane values are spliced unquoted into `/bin/sh -c` argv and the persisted ProxyCommand, so only a plain path
# alphabet is accepted: no whitespace, quote, `%` (an ssh token) or shell operator can reach either.
_LANE_VALUE_RE = re.compile(r"[A-Za-z0-9_./-]+")
_LANE_KEYS = ("bundle", "env_file", "shim", "interpreter", "members")
_WIRE_MANIFEST = "wire-manifest.txt"


def _plugin_source(spec: Optional[dict[str, Any]]) -> str:
    """The spec's ``plugin_source``, default :data:`FORK_REPO`."""
    source = spec.get("plugin_source") if isinstance(spec, dict) else None
    if source is None:
        return FORK_REPO
    if isinstance(source, str) and "://" in source and source.endswith(".git") and "/plugins/" not in source:
        return source
    if isinstance(source, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", source):
        return source
    raise ValueError(f"plugin_source must be owner/repo or a git URL ending in .git (spec has {source!r})")


def _plugin_git_url(source: str) -> str:
    """The git URL `hermes plugins install <source>/plugins/<name>` clones (plugins_cmd.py owner/repo shorthand)."""
    return source if "://" in source else f"https://github.com/{source}.git"


def _strip_ansi(text: Optional[str]) -> str:
    return _ANSI_RE.sub("", text or "")


def _ssh_lane(spec: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The spec's top-level ``ssh_lane`` (None when absent), shape-checked: ``bundle`` and
    ``interpreter`` absolute, ``env_file``/``shim``/``members`` relative to the bundle."""
    lane = spec.get("ssh_lane")
    if lane is None:
        return None
    if not isinstance(lane, dict):
        raise ValueError(f"ssh_lane must be a mapping, got {lane!r}")
    unknown = sorted(set(lane) - set(_LANE_KEYS))
    if unknown:
        raise ValueError(f"ssh_lane has unknown key(s) {unknown}; allowed: {list(_LANE_KEYS)}")
    members = lane.get("members") or []
    if not isinstance(members, list):
        raise ValueError(f"ssh_lane.members must be a list of bundle-relative files, got {members!r}")
    out: dict[str, Any] = {}
    for key in ("bundle", "env_file", "shim", "interpreter"):
        out[key] = lane.get(key)
    out["members"] = list(members)
    for key, value in [(k, out[k]) for k in ("bundle", "env_file", "shim", "interpreter")] + [
            ("members", m) for m in members]:
        if not isinstance(value, str) or not _LANE_VALUE_RE.fullmatch(value):
            raise ValueError(f"ssh_lane.{key} must be a plain path ([A-Za-z0-9_./-]), got {value!r}")
        absolute = key in ("bundle", "interpreter")
        if value.startswith("/") != absolute:
            raise ValueError(f"ssh_lane.{key} must be {'an absolute' if absolute else 'a bundle-relative'} path, "
                             f"got {value!r}")
        if ".." in value.split("/"):
            raise ValueError(f"ssh_lane.{key} must not contain a '..' component, got {value!r}")
    out["bundle"] = out["bundle"].rstrip("/") or "/"
    return out


def _lane_files(lane: dict[str, Any]) -> list[str]:
    return [f"{lane['bundle']}/{rel}" for rel in (lane["env_file"], lane["shim"], *lane["members"])]


def _preflight_ssh_lane(lane: Optional[dict[str, Any]]) -> None:
    """Refuse an incomplete lane bundle before any sandbox operation: the installer reaches openshell, and every
    worker ssh reaches its sandbox, only through these files (the lane's host tooling stages them)."""
    if lane is None:
        return
    for path in _lane_files(lane):
        p = Path(path)
        if not p.is_file() or p.stat().st_size == 0:
            raise ValueError(f"ssh_lane: {path} is missing or empty; stage the lane bundle {lane['bundle']} "
                             "before installing; no sandbox was changed")


# The ssh lane of the install in progress, set by apply()/phase_a() once the bundle preflight admits it, so a step
# run outside an install (a plan, a unit-level executor call) keeps the bare `openshell` argv.
_ACTIVE_LANE: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar("osh_ssh_lane", default=None)


def _openshell_env() -> dict[str, str]:
    return {**os.environ, "NO_COLOR": "1"}

# OpenShell CLI generation. "0.0" is the 0.0.72 box lane (unchanged); "0.1" is the
# OpenShell 0.1.2 CLI (refs/OpenShell@v0.1.2 crates/openshell-cli). The two cannot be mixed
# against one gateway (docs/upgrade/0-1-0.mdx:25), so the spec selects one.
OPENSHELL_API_LEGACY = "0.0"
OPENSHELL_API_V01 = "0.1"
_DEFAULT_WORKSPACE = "default"
# 0.1: the trailing command IS the sandbox main process; exit 0 leaves it Completed and
# unusable (overview.mdx:23-33), so workers run a non-listening long-running command.
V01_MAIN_COMMAND = ("sleep", "infinity")
# 0.1 delete is asynchronous (DELETION_OUTCOME_ACCEPTED); a create while the record still
# exists fails AlreadyExists (run.rs:686-693). Bounded wait before re-create.
_DELETE_WAIT_POLLS = 60
_DELETE_WAIT_INTERVAL_S = 2.0
_LIST_PAGE_LIMIT = 100  # safety bound on `sandbox list` pagination
_V01_CREATE_TIMEOUT_S = 900


def openshell_api(spec: dict[str, Any]) -> str:
    egress = spec.get("egress") if isinstance(spec, dict) else None
    api = egress.get("openshell_api", OPENSHELL_API_LEGACY) if isinstance(egress, dict) else OPENSHELL_API_LEGACY
    if api not in (OPENSHELL_API_LEGACY, OPENSHELL_API_V01):
        raise ValueError(f"egress.openshell_api must be '0.0' or '0.1' (spec has {api!r})")
    return api


def _workspace(spec: dict[str, Any]) -> str:
    egress = spec.get("egress") if isinstance(spec, dict) else None
    ws = egress.get("workspace", _DEFAULT_WORKSPACE) if isinstance(egress, dict) else _DEFAULT_WORKSPACE
    return ws if isinstance(ws, str) and ws else _DEFAULT_WORKSPACE


def _openshell_argv(spec: Optional[dict[str, Any]], *args: str) -> list[str]:
    """One openshell invocation, ``openshell [--workspace W] <args>``. 0.1 ALWAYS passes the
    workspace, the same shape as compose's provision plan: without the flag the CLI falls back to
    OPENSHELL_WORKSPACE from the caller's env (crates/openshell-cli/src/main.rs:436-477), and the
    sandbox could land in a workspace other than the one the rendered ssh alias names. ``spec=None``
    takes ``args`` as given: a planned step already carries the flag. Inside an install whose ssh
    lane the preflight admitted, the call runs the lane's shim by its interpreter after sourcing its
    env file (the shape of the lane ProxyCommand); a plan never sees a lane, so its steps stay bare."""
    if spec is not None and openshell_api(spec) == OPENSHELL_API_V01:
        args = ("--workspace", _workspace(spec), *args)
    lane = _ACTIVE_LANE.get()
    if lane is None:
        return ["openshell", *args]
    bundle = lane["bundle"]
    return ["/bin/sh", "-c", '. "$0" && exec "$@"', f"{bundle}/{lane['env_file']}", lane["interpreter"],
            f"{bundle}/{lane['shim']}", *args]


def _main_command(spec: dict[str, Any]) -> list[str]:
    """0.1: the sandbox main process, ``egress.sandbox_command`` (default ``sleep infinity``,
    the broker's default ``sandbox_command``). compose validates the same key."""
    egress = spec.get("egress") if isinstance(spec, dict) else None
    cmd = egress.get("sandbox_command") if isinstance(egress, dict) else None
    if cmd is None:
        return list(V01_MAIN_COMMAND)
    if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
        raise ValueError(f"egress.sandbox_command must be a non-empty argv list (spec has {cmd!r})")
    return list(cmd)


def _ssh_alias(sandbox: str, spec: Optional[dict[str, Any]] = None) -> str:
    """The Host alias ``openshell sandbox ssh-config`` emits: ``openshell-<name>`` on 0.0.72,
    ``openshell-<name>.<workspace>`` on 0.1 (crates/openshell-cli/src/ssh.rs:1980-1982)."""
    if spec is not None and openshell_api(spec) == OPENSHELL_API_V01:
        return f"openshell-{sandbox}.{_workspace(spec)}"
    return f"openshell-{sandbox}"


def _legacy_seccomp():
    import importlib.util
    path = Path(__file__).resolve().parent / "legacy_seccomp.py"
    spec = importlib.util.spec_from_file_location("_osh_installer_legacy_seccomp", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_trust():
    # By path, not a relative import: install-into-sandbox.sh runs this file as a script.
    import importlib.util
    path = Path(__file__).resolve().parent / "trust.py"
    spec = importlib.util.spec_from_file_location("_osh_trust_installer", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_trust = _load_trust()


class Step:
    """One ordered install step. ``command`` is a hermes/openshell argv vector (executed
    via subprocess) or a ``#``-prefixed action line (backup / managed write / default
    edit / room create, executed in-process). ``tag`` classifies it for the executor;
    ``data`` carries a structured payload (e.g. a room's id/name/members) the executor
    needs beyond the human-readable action line.

    A plain class (not a dataclass) so it imports cleanly via
    ``importlib.util.module_from_spec`` without ``sys.modules`` registration."""

    __slots__ = ("command", "data", "tag")

    def __init__(self, command: Any, tag: str, data: Any = None) -> None:
        self.command = command
        self.tag = tag
        self.data = data

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Step({self.command!r}, {self.tag!r})"

    def __eq__(self, other: object) -> bool:
        return (isinstance(other, Step) and self.command == other.command
                and self.tag == other.tag and self.data == other.data)


def _require_home() -> Path:
    """The active HERMES_HOME for this install. Requires it to be set EXPLICITLY (env or a
    bound override) — the installer targets a specific sandbox home, so it must fail closed
    rather than fall back to ``get_hermes_home()``'s platform default (which would silently
    edit the caller's real ``~/.hermes``) or resolve paths to ``/`` / the cwd. When set, it
    resolves through Hermes's profile-aware resolver."""
    if os.environ.get("HERMES_HOME", "").strip():
        try:
            from hermes_constants import get_hermes_home
            return get_hermes_home()
        except Exception:
            logger.debug("_require_home failed", exc_info=True)
            return Path(os.environ["HERMES_HOME"].strip())
    try:
        from hermes_constants import get_hermes_home_override
        override = get_hermes_home_override()
        if override:
            return Path(override)
    except Exception:
        logger.debug("_require_home failed", exc_info=True)
    raise ValueError("HERMES_HOME is not set; the installer refuses to resolve paths to the wrong home")


def _managed_dir() -> Optional[str]:
    """The managed-config dir, via Hermes's resolver (``HERMES_MANAGED_DIR`` then the
    POSIX ``/etc/hermes`` default, existence-gated) when importable, else the env var.
    Returns None when none is resolvable — callers that must write fail closed."""
    try:
        from hermes_cli.managed_scope import get_managed_dir
        resolved = get_managed_dir()
        if resolved is not None:
            return str(resolved)
    except Exception:
        logger.debug("_managed_dir failed", exc_info=True)
    return os.environ.get("HERMES_MANAGED_DIR", "").strip() or None


def load_spec(spec_path: Any) -> dict[str, Any]:
    return yaml.safe_load(Path(spec_path).read_text(encoding="utf-8-sig")) or {}


def _coworker_roles(spec: dict[str, Any]) -> list[str]:
    """Served coworker roles, in spec-declared order (never the default profile)."""
    types = spec.get("types") or {}
    default_profile = spec.get("default_profile", "default")
    return [name for name in types if name != default_profile]


def _type_provider_names(spec: dict[str, Any], role: str) -> list[str]:
    """The OpenShell providers a role binds at sandbox create, in declared order (deduped),
    each checked against the top-level ``providers:`` catalog. Mirrors compose's provider
    resolution without importing compose (the dry-run runs before the plugin is installed)."""
    names = ((spec.get("types") or {}).get(role) or {}).get("providers")
    if names is None:
        return []
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ValueError(f"{role}: providers must be a list of provider names, got {names!r}")
    catalog = spec.get("providers") or {}
    out: list[str] = []
    for name in names:
        if name not in catalog:
            raise ValueError(
                f"{role}: unknown provider {name!r} (not declared in the top-level providers: catalog)")
        if name not in out:
            out.append(name)
    return out


def _require_openshell(spec: dict[str, Any]) -> None:
    """Refuse a spec this installer must not act on, before any state collection or install,
    so a wrong spec cannot install/enable plugins and only then fail (the entry points call
    this first). It must be an openshell fleet AND declare the pinned offline lane: the
    Phase-A scan guard and the default-config firecrawl union exist only for that lane, the
    same opt-in the render's lane enforcements key on."""
    substrate = spec.get("substrate")
    if substrate != "openshell":
        raise ValueError(f"install-openshell requires substrate: openshell (spec has {substrate!r})")
    if openshell_api(spec) == OPENSHELL_API_V01:
        # An OpenShell 0.1 fleet has no box lane; compose enforces the rest of the 0.1
        # contract (pullable image, provider profile inference, no lane keys).
        image = (spec.get("egress") or {}).get("sandbox_image")
        if not isinstance(image, str) or not image or image.startswith("localhost/"):
            raise ValueError("install-openshell (openshell_api 0.1) requires a pullable "
                             f"egress.sandbox_image (spec has {image!r})")
        return
    egress = spec.get("egress")
    lane = egress.get("pinned_offline_lane") if isinstance(egress, dict) else None
    if lane is not True:
        raise ValueError(
            f"install-openshell requires egress.pinned_offline_lane: true (spec has {lane!r})")


def _spine_enabled(spec: dict[str, Any], spec_path: Any) -> list[str]:
    """plugins.enabled as the RENDER sees it — resolved from the referenced spine's
    ``config`` block (the canonical source; there is no top-level mirror)."""
    enabled: list[str] = []
    if spec_path is None:
        return enabled
    spines = spec.get("spines") or {}
    base = Path(spec_path).parent
    for entry in spines.values():
        src = (entry or {}).get("source")
        if not src:
            continue
        spine = yaml.safe_load((base / src).read_text(encoding="utf-8-sig")) or {}
        for name in ((spine.get("config") or {}).get("plugins") or {}).get("enabled") or []:
            if name not in enabled:
                enabled.append(name)
    return enabled


def enabled_plugins(spec: dict[str, Any], spec_path: Any) -> list[str]:
    """The installer-visible plugin set: the SPINE's ``config.plugins.enabled`` — the
    canonical source compose renders from. There is no top-level mirror. Fails closed if
    the spine declares none; if a top-level mirror is present anyway it must not diverge,
    so the installed set can never silently differ from the set the render enables."""
    spine = _spine_enabled(spec, spec_path)
    if not spine:
        raise ValueError("spine config.plugins.enabled is empty; the installer has no plugin set to bootstrap")
    top = list((spec.get("plugins") or {}).get("enabled") or [])
    if top and set(top) != set(spine):
        raise ValueError(
            f"top-level plugins.enabled {top} diverges from the spine-resolved set "
            f"{spine}; the installer would install a different plugin set than the render enables"
        )
    # OSH-F64.b (ADR §D4): under the single-authority posture the render scrubs podman-onecli from
    # every rendered config (it is inert here), so the installer must not bootstrap it either —
    # else install would re-enable a plugin the render removed. The legacy path (no
    # inference_provider) keeps the spine set unchanged.
    if "inference_provider" in (spec.get("egress") or {}):
        return [name for name in spine if name != "podman-onecli"]
    return spine


def _spine_entries(spec: dict[str, Any], spec_path: Any) -> dict[str, Any]:
    """The ``plugins.entries`` the render merges from the referenced spine's ``config``.
    Seeds the in-place default-profile edit so a setting the veto needs in the default
    home (e.g. ``nv-fleet-gates.settings.edges_db_path``, which `hermes wire add` reads
    with no default) is present there, not only in the rendered coworker profiles."""
    entries: dict[str, Any] = {}
    if spec_path is None:
        return entries
    base = Path(spec_path).parent
    for entry in (spec.get("spines") or {}).values():
        src = (entry or {}).get("source")
        if not src:
            continue
        spine = yaml.safe_load((base / src).read_text(encoding="utf-8-sig")) or {}
        for name, e in (((spine.get("config") or {}).get("plugins") or {}).get("entries") or {}).items():
            if isinstance(e, dict):
                entries[name] = e
    return entries


def _get_dotted(cfg: dict[str, Any], dotted: str) -> tuple[bool, Any]:
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _set_dotted(cfg: dict[str, Any], dotted: str, value: Any) -> None:
    cur = cfg
    parts = dotted.split(".")
    for part in parts[:-1]:
        if part not in cur:
            cur[part] = {}
        elif not isinstance(cur[part], dict):
            # An operator-owned non-mapping value (scalar, list, or explicit YAML null) sits
            # where this edit needs a mapping — fail closed rather than discard it, so a
            # present key is never silently replaced (the preservation contract).
            raise ValueError(
                f"refusing to overwrite the operator's non-mapping value at {part!r} "
                f"while setting {dotted!r}; resolve the conflict by hand, then re-run"
            )
        cur = cur[part]
    cur[parts[-1]] = value


# OSH-F64.b: a diff value of this sentinel means "DELETE this dotted key from the existing default
# config", not "set it to None". A null would leave the key present (and `secrets.onecli: null`
# still reads as a configured block); the single-authority upgrade must REMOVE the inherited OneCLI
# state, so the diff carries an explicit delete marker that apply_config_diff honours.
_DELETE = object()


def _del_dotted(cfg: dict[str, Any], dotted: str) -> bool:
    """Remove ``dotted`` from ``cfg`` if present. Returns True when something was removed.
    Then prunes, innermost first, every parent mapping the delete left empty, stopping at the
    first parent that still holds a key, so an operator's sibling key keeps its parent."""
    parts = dotted.split(".")
    stack = []
    cur: Any = cfg
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return False
        stack.append((cur, part))
        cur = cur[part]
    if not isinstance(cur, dict) or parts[-1] not in cur:
        return False
    del cur[parts[-1]]
    for parent, key in reversed(stack):
        if isinstance(parent.get(key), dict) and not parent[key]:
            del parent[key]
        else:
            break
    return True


_WEBHOOK_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
_WEBHOOK_ROUTE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _default_webhook_keys(spec: dict[str, Any]) -> dict[str, Any]:
    """R2-a: the dotted ``platforms.webhook.*`` keys the 0.1 default edit owns, from the spec's
    ``default_config.platforms.webhook``. ``{}`` when the spec declares none (the edit is then
    byte-unchanged). Fails closed on anything it would otherwise drop or widen: the bind must be
    loopback (G2: no Route in the MVP; the GitLab poller forwards on pod loopback), the port numeric,
    and only ``enabled`` / ``extra.{host,port,routes}`` are carried. Each route is replaced whole,
    other routes on the operator's config are kept."""
    platforms = (spec.get("default_config") or {}).get("platforms")
    block = platforms.get("webhook") if isinstance(platforms, dict) else None
    if block is None:
        return {}
    if not isinstance(block, dict) or set(block) - {"enabled", "extra"}:
        raise ValueError("default_config.platforms.webhook may carry only 'enabled' and 'extra'")
    enabled = block.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("default_config.platforms.webhook.enabled must be true or false")
    extra = block.get("extra") or {}
    if not isinstance(extra, dict) or set(extra) - {"host", "port", "routes"}:
        raise ValueError("default_config.platforms.webhook.extra may carry only host, port and routes")
    host, port, routes = extra.get("host"), extra.get("port"), extra.get("routes") or {}
    if host not in _WEBHOOK_LOOPBACK_HOSTS:
        raise ValueError(
            f"default_config.platforms.webhook.extra.host must be loopback {list(_WEBHOOK_LOOPBACK_HOSTS)} "
            f"(the gateway-agent pod has no Route or Service for it), got {host!r}")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"default_config.platforms.webhook.extra.port must be 1..65535, got {port!r}")
    if not isinstance(routes, dict):
        raise ValueError("default_config.platforms.webhook.extra.routes must be a mapping")
    keys: dict[str, Any] = {
        "platforms.webhook.enabled": enabled,
        "platforms.webhook.extra.host": host,
        "platforms.webhook.extra.port": port,
    }
    for name, route in routes.items():
        if not isinstance(name, str) or not _WEBHOOK_ROUTE_NAME.fullmatch(name) or not isinstance(route, dict):
            raise ValueError(f"default_config.platforms.webhook.extra.routes: bad route {name!r}")
        keys[f"platforms.webhook.extra.routes.{name}"] = copy.deepcopy(route)
    return keys


def _desired_default(
    existing: dict[str, Any], spec: dict[str, Any], enabled: list[str], entries: dict[str, Any]
) -> dict[str, Any]:
    """The OSH-owned default-config values, computed from the spec + the resolved plugin
    set + the spine's plugin entries. ``plugins.enabled`` is a UNION with whatever the
    operator already had, so an unrelated enabled plugin is never dropped; each enabled
    plugin's spine ``settings`` are set under ``plugins.entries.<name>.settings`` so the
    default home carries what the veto/OneCLI need (e.g. ``edges_db_path``) — sibling keys
    on those entries and unrelated entries are left untouched. Under ``egress.inference_provider``
    it also carries the route reconcile (``_route_reconcile``)."""
    roles = _coworker_roles(spec)
    egress = spec.get("egress") or {}
    gated = "inference_provider" in egress
    have, cur_enabled = _get_dotted(existing, "plugins.enabled")
    merged = list(cur_enabled) if have and isinstance(cur_enabled, list) else []
    for name in enabled:
        if name not in merged:
            merged.append(name)
    # Under single authority podman-onecli is inert and the render removes it (enabled_plugins
    # already drops it from `enabled`), but the UNION above re-adds it from an upgraded home's
    # existing plugins.enabled. Filter it from the union too — else an in-place default upgrade
    # would re-enable the plugin the render scrubbed.
    if gated:
        merged = [name for name in merged if name != "podman-onecli"]
    desired: dict[str, Any] = {
        "gateway.multiplex_profiles": True,
        "plugins.enabled": merged,
    }
    # The single-authority upgrade must also DELETE the inherited OneCLI state an earlier
    # (legacy / non-gated) install left in the default home — the podman-onecli settings entry and
    # the secrets.onecli block — matching the render's scrub (compose.py). Emit a delete only when
    # the key is actually present, so a clean/gated home plans no edit (idempotence AC-1).
    if gated:
        for dotted in ("plugins.entries.podman-onecli", "secrets.onecli"):
            present, _ = _get_dotted(existing, dotted)
            if present:
                desired[dotted] = _DELETE
    for name in enabled:
        settings = ((entries.get(name) or {}).get("settings")) if isinstance(entries.get(name), dict) else None
        if isinstance(settings, dict) and settings:
            _, cur = _get_dotted(existing, f"plugins.entries.{name}.settings")
            base = cur if isinstance(cur, dict) else {}
            # Deep-merge onto any existing settings so an unrelated operator key on the
            # same entry survives (never a wholesale replace).
            desired[f"plugins.entries.{name}.settings"] = _deep_merge(base, settings)
    # §D8 route 1: the render disables the firecrawl providers on the five served configs
    # (installed via `profile install`), but the gateway default is edited in place here, so
    # union plugins.disabled onto it too — else the multiplex HOST still loads firecrawl.
    # Order-stable + dedup'd so a re-run is a no-op (the idempotence AC-1 asserts), and an
    # operator-set disable is preserved.
    have_disabled, cur_disabled = _get_dotted(existing, "plugins.disabled")
    merged_disabled = list(cur_disabled) if have_disabled and isinstance(cur_disabled, list) else []
    for name in ("web-firecrawl", "browser-firecrawl"):
        if name not in merged_disabled:
            merged_disabled.append(name)
    desired["plugins.disabled"] = merged_disabled
    # On a 0.1 fleet the gateway default IS the hermes-gateway-agent pod's root
    # config, and the only webhook listener of the fleet lives there (legacy seccomp: none in workers).
    # Carry the spec's default_config.platforms.webhook (loopback bind + named routes, e.g. the GitLab
    # poller's `gitlab` route) into the in-place edit; compose validates the routes themselves.
    if openshell_api(spec) == OPENSHELL_API_V01:
        desired.update(_default_webhook_keys(spec))
    # onecli-onboard reads profile_secret_sets from this gateway default, which is edited in
    # place here, not installed from the render. Carry the served-role grants under openshell,
    # retaining any operator-managed identity, stripped to match the render's validated value.
    secret_ids = egress.get("onecli_secret_ids")
    # OSH-F64.b (ADR §D4): under the single-authority inference posture (egress.inference_provider
    # present) the OneCLI chain-dial is superseded — the gateway default must NOT carry the §D7.1
    # grant map, so profile_secret_sets stays empty (matching the render, compose.py). The legacy
    # §D7 path (no inference_provider) is byte-unchanged.
    if secret_ids and spec.get("substrate") == "openshell" and not gated:
        key = "plugins.entries.podman-onecli.settings"
        if isinstance(desired.get(key), dict):
            settings = dict(desired[key])
        else:
            _, cur = _get_dotted(existing, key)
            settings = dict(cur) if isinstance(cur, dict) else {}
        grants = dict(settings.get("profile_secret_sets") or {})
        for role in roles:
            grants[role] = [s.strip() for s in secret_ids]
        settings["profile_secret_sets"] = grants
        desired[key] = settings
    if spec.get("substrate") == "openshell":
        # The default home is edited in place, not rendered, so it lacks the rendered fleet
        # selector the keyless NO_PROXY strip keys on; this marker stands in for it.
        own = f"plugins.entries.{_trust.PLUGIN_KEY}.settings"
        if isinstance(desired.get(own), dict):
            desired[own] = {**desired[own], _trust.FLEET_MARKER: True}
        else:
            desired[f"{own}.{_trust.FLEET_MARKER}"] = True
        desired.update(_trust_keys(existing, spec))
    if gated:
        desired.update(_route_reconcile(existing, spec))
    return desired


@functools.cache
def _load_compose():
    # By path like _load_trust: the staged planner runs as a script beside compose.py. Cached per
    # installer instance so it is always the compose beside THIS file. compose's frozen @dataclass
    # resolves cls.__module__ through sys.modules, so register it before exec.
    import importlib.util
    name = "_nv_compose_installer"
    path = Path(__file__).resolve().parent.parent / "compose.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Top-level subtrees _desired_default already owns (plugin set, OneCLI deletes, trust keys).
_ROUTE_EXCLUDED = ("plugins", "secrets")


def _route_reconcile(existing: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """The dotted-key edit that makes the existing default's route/auth surface equal to the
    render's: compose's own validator and enforcer run on a copy of ``existing``, and only the
    difference is returned (``_DELETE`` for a key the enforcer removed)."""
    compose = _load_compose()
    validate = (compose._validate_openshell_inference_provider_v01 if openshell_api(spec) == OPENSHELL_API_V01
                else compose._validate_openshell_inference_provider)
    provider = validate(spec["egress"]["inference_provider"])
    enforced = copy.deepcopy(existing)
    compose._enforce_openshell_inference_provider(enforced, spec.get("default_profile", "default"), provider)
    out: dict[str, Any] = {}
    _route_walk(
        "",
        {k: v for k, v in existing.items() if k not in _ROUTE_EXCLUDED},
        {k: v for k, v in enforced.items() if k not in _ROUTE_EXCLUDED},
        out,
    )
    return out


def _route_walk(prefix: str, have: dict[Any, Any], want: dict[Any, Any], out: dict[str, Any]) -> None:
    for key, cur in have.items():
        if key not in want:
            out[prefix + key] = _DELETE
        elif cur != want[key]:
            sub = want[key]
            # providers is replaced whole (a fresh map). A child key the dotted vocabulary cannot
            # spell (a dot, a non-str) sets its parent whole, else _del_dotted would miss it.
            if (prefix + key != "providers" and isinstance(cur, dict) and isinstance(sub, dict)
                    and all(isinstance(k, str) and "." not in k for k in (*cur, *sub))):
                _route_walk(f"{prefix}{key}.", cur, sub, out)
            else:
                out[prefix + key] = sub
    for key, val in want.items():
        if key not in have:
            out[prefix + key] = val


def _trust_keys(existing: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """The two ``secrets.*`` keys a spec declaring ``egress.openshell_trust`` adds to a home."""
    trust = _trust.trust_from_spec(spec)
    if trust is None:
        return {}
    _, sources = _get_dotted(existing, "secrets.sources")
    return {
        f"secrets.{_trust.SOURCE_NAME}": _trust.trust_block(trust),
        "secrets.sources": _trust.with_trust_source(sources),
    }


def _preflight_trust_inputs(spec: dict[str, Any], existing: dict[str, Any]) -> None:
    """Refuse an input that outranks the start-time trust/NO_PROXY guards before any step."""
    if spec.get("substrate") != "openshell":
        return
    managed = _managed_dir()
    _trust.preflight_install(existing, _require_home(), Path(managed) if managed else None,
                             keyed=_trust.trust_from_spec(spec) is not None)


def install_trust(spec_path: Any) -> dict[str, Any]:
    """``hermes coworker install-trust``: merge only the rendered trust keys into the active
    gateway home of an openshell spec that ``install-openshell`` does not install."""
    spec = load_spec(spec_path)
    if spec.get("substrate") != "openshell":
        raise ValueError(f"install-trust requires substrate: openshell (spec has {spec.get('substrate')!r})")
    if _trust.trust_from_spec(spec) is None:
        raise ValueError(
            f"install-trust requires {_trust.SPEC_KEY} (the live OpenShell bundle) in the spec")
    home = _require_home()
    cfg_path = home / "config.yaml"
    existing = (yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig")) or {}) if cfg_path.exists() else {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
    _preflight_trust_inputs(spec, existing)
    diff = {k: v for k, v in _trust_keys(existing, spec).items() if _get_dotted(existing, k) != (True, v)}
    if diff:
        _atomic_write_yaml(cfg_path, apply_config_diff(existing, diff))
    return {"ok": True, "home": str(home), "changed": sorted(diff)}


def default_config_diff(
    existing: dict[str, Any], spec: Any, *, backup_present: bool = False
) -> tuple[str, dict[str, Any], bool]:
    """Compute the OSH-owned default-config edit for an EXISTING default profile.

    Returns ``(backup_path, diff, backup_required)``. ``diff`` maps a dotted key to its
    desired value for every OSH-owned key that is absent or differs; unrelated keys are
    never touched. ``backup_required`` is True only when there is something to change
    AND no backup already exists — so a second run of an installed home takes no second
    backup and plans no edit."""
    data = spec if isinstance(spec, dict) else load_spec(spec)
    spec_path = None if isinstance(spec, dict) else spec
    desired = _desired_default(
        existing, data, enabled_plugins(data, spec_path), _spine_entries(data, spec_path)
    )
    diff: dict[str, Any] = {}
    for dotted, want in desired.items():
        have, cur = _get_dotted(existing, dotted)
        if not have or cur != want:
            diff[dotted] = want
    backup_path = os.path.join(str(_require_home()), "config.yaml" + _BACKUP_SUFFIX)
    backup_required = bool(diff) and not backup_present
    return backup_path, diff, backup_required


def apply_config_diff(config: dict[str, Any], diff: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``config`` with the dotted-key ``diff`` applied. Unrelated
    keys are preserved verbatim (never clobbered). A ``_DELETE`` value removes the key
    (OSH-F64.b single-authority upgrade), rather than setting it to ``None``."""
    out = copy.deepcopy(config) if isinstance(config, dict) else {}
    for dotted, value in diff.items():
        if value is _DELETE:
            _del_dotted(out, dotted)
        else:
            _set_dotted(out, dotted, copy.deepcopy(value))
    return out


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    for key, value in (overlay or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def managed_config_diff(
    existing_managed: dict[str, Any], rendered_managed: dict[str, Any]
) -> dict[str, Any]:
    """Deep-merge the FULL rendered managed fragment onto the existing managed config: the
    fleet-uniform GOV-F23 approval policy (``approvals.*`` / ``security.approval.*``) AND the
    ``nv-fleet-gates`` settings (``profile_roles`` + ``expected_ssh_host``) the render emits.
    Rendered keys win on conflict — the fleet policy is machine-wide and authoritative — while
    any UNRELATED machine policy the operator keeps there is preserved by the deep merge. (An
    nv-fleet-gates-only merge would silently drop the rendered approval floor, GOV-F23.)

    The two fleet maps (``profile_roles``, ``expected_ssh_host``) are replaced whole, not merged:
    a role an older render had but this one does not must not survive into the veto's map."""
    merged = _deep_merge(existing_managed or {}, rendered_managed or {})
    rendered_settings = _get_dotted(rendered_managed or {}, f"plugins.entries.{_FLEET_GATES}.settings")[1]
    if isinstance(rendered_settings, dict):
        for key in ("profile_roles", "expected_ssh_host"):
            if key in rendered_settings:
                merged["plugins"]["entries"][_FLEET_GATES]["settings"][key] = copy.deepcopy(rendered_settings[key])
    return merged


def _plugin_step(prefix: list[str], name: str, ref: str, state: Optional[dict[str, Any]],
                 source: str = FORK_REPO) -> Optional[Step]:
    """One state-aware plugin step. ``state`` is ``{ref, enabled}`` for an already
    installed plugin, or None if absent. Returns None when nothing is needed (present +
    enabled at the pinned ref), so a re-run of an installed home plans no plugin work."""
    src = f"{source}/plugins/{name}"
    if state is None:
        return Step(prefix + ["plugins", "install", src, "--ref", ref, "--enable"], "plugin_install")
    if state.get("ref") != ref:
        return Step(prefix + ["plugins", "install", src, "--ref", ref, "--force", "--enable"], "plugin_force")
    if not state.get("enabled", False):
        return Step(prefix + ["plugins", "enable", name], "plugin_enable")
    return None


def _snapshot_dir(plugins_dir: str) -> str:
    """Where snapshots of ``plugins_dir`` live: ``<plugins parent>/.osh-f64-backups/plugins``."""
    return str(Path(plugins_dir).parent / _SNAPSHOT_ROOT / "plugins")


def _snapshot_step(plugins_dir: str, name: str) -> Step:
    """Snapshot a plugin's directory + the shared install-metadata sidecar before a
    ``--force`` reinstall overwrites them, so a rollback can restore the prior version. The
    snapshot goes outside the scanned plugins dir (``_snapshot_dir``)."""
    target = _snapshot_dir(plugins_dir)
    return Step(
        f"# snapshot {plugins_dir}/{name} + {plugins_dir}/{_SIDECAR} -> {target} before reinstall",
        "plugin_snapshot",
        data={"plugin_dir": f"{plugins_dir}/{name}", "sidecar": f"{plugins_dir}/{_SIDECAR}",
              "snapshot_dir": target},
    )


def _legacy_snapshots(plugins_dir: Path) -> list[str]:
    """Snapshot dirs an older installer left INSIDE ``plugins_dir`` (``<name>.osh-f64.bak``)."""
    if not plugins_dir.is_dir():
        return []
    return sorted(str(p) for p in plugins_dir.iterdir()
                  if p.is_dir() and not p.is_symlink() and p.name.endswith(_BACKUP_SUFFIX))


def _render_out_dir() -> str:
    """Deterministic, home-relative staging dir for the compose output — printed in the
    dry-run transcript but never created by it, so two runs are byte-identical."""
    return os.path.join(str(_require_home()), ".osh-f64", "render")


def _profile_drifted(role: str, digests: dict[str, Any]) -> bool:
    d = digests.get(role) or {}
    cur, want = d.get("current"), d.get("desired")
    return cur is not None and want is not None and cur != want


# health: allow CC -- one ordered, state-aware plan: backups first, then each step only when the home state says it is missing, so a fully-installed home plans no mutation
def build_plan(home_state: dict[str, Any], spec_path: Any, ref: str, policy_root: Optional[str] = None) -> list[Step]:
    """The full ordered, state-aware install plan. Backups come FIRST (before any
    ``plugins install/enable`` rewrites config.yaml). A fully-installed home plans no
    mutating step; ``hermes gateway restart`` is emitted only when something changed.

    ``home_state`` gives ``profiles`` (a list of installed role names) and
    ``managed_installed`` (a bool), with an optional ``profile_digests`` map for drift; a
    listed profile with no drift info is present + unchanged.
    """
    spec = load_spec(spec_path)
    plugins = enabled_plugins(spec, spec_path)
    source = _plugin_source(spec)
    roles = _coworker_roles(spec)
    home = str(_require_home())
    managed_dir = _managed_dir() or ""
    out = _render_out_dir()

    default_config = home_state.get("default_config") or {}
    _preflight_trust_inputs(spec, default_config)
    installed = home_state.get("plugins") or {}
    profile_plugins = home_state.get("profile_plugins") or {}
    installed_profiles = list(home_state.get("profiles") or [])
    profile_digests = home_state.get("profile_digests") or {}
    managed_installed = bool(home_state.get("managed_installed"))
    installed_wires = home_state.get("wires")
    installed_rooms = home_state.get("rooms")
    backup_present = bool(home_state.get("backup_present"))

    steps: list[Step] = []
    mutated = False

    # Legacy snapshots inside a scanned plugins dir shadow the fresh install under the same key,
    # so they move out first — on every run that finds one, --force planned or not.
    legacy = list(home_state.get("legacy_snapshots") or [])
    if legacy:
        dirs = sorted({str(Path(p).parent) for p in legacy})
        steps.append(Step(f"# migrate legacy plugin snapshots out of {', '.join(dirs)}",
                          "legacy_snapshot_migrate", data={"snapshots": legacy}))
        mutated = True

    # Step 0 — snapshot the ORIGINAL config(s) BEFORE any mutation: a later `plugins
    # install --enable` rewrites config.yaml, and the managed write overwrites the veto
    # fragment. One backup step; its executor snapshots each file that exists and has no
    # snapshot yet, so a MANAGED-ONLY change (default diff empty) is still backed up.
    _, diff, backup_required = default_config_diff(default_config, spec_path, backup_present=backup_present)
    managed_cfg = Path(managed_dir, "config.yaml") if managed_dir else None
    # Record the managed config's ORIGINAL state before the §D6 scan-guard write creates/mutates
    # it: a .bak when it exists now, else an .absent marker. Recording absence matters as much as
    # recording content — otherwise a later phase snapshots the installer's own scan-guard file
    # and rollback restores plugins.scan_on_install: false instead of the original absence.
    managed_backup_needed = (
        not managed_installed and managed_cfg is not None
        and not managed_cfg.with_suffix(managed_cfg.suffix + _BACKUP_SUFFIX).exists()
        and not managed_cfg.with_suffix(managed_cfg.suffix + _ABSENT_SUFFIX).exists()
    )
    if backup_required or managed_backup_needed:
        backup_targets = [f"{home}/config.yaml"]
        if managed_backup_needed:
            backup_targets.append(f"{managed_dir}/config.yaml")
        steps.append(Step(f"# backup {' and '.join(backup_targets)} before any mutation", "backup"))
        mutated = True

    # §D6 scan-guard — write plugins.scan_on_install: false to the managed config BEFORE Phase
    # A's first `plugins install`. The install-time scanner returns a DANGEROUS verdict on the
    # first-party fleet plugins (false positives) that --force cannot override
    # (plugin_guard.py:332-335); the durable step-4 managed write runs AFTER the installs, so the
    # guard is established here first (managed_config_diff is a pure deep-merge, so any pre-seeded
    # operator keys survive). Skipped once the managed fragment already carries it (managed_installed).
    if not managed_installed:
        steps.append(Step(
            f"# write plugins.scan_on_install: false -> {managed_dir}/config.yaml "
            "(§D6 install-scan guard, before any plugins install)",
            "scan_guard_write",
        ))
        mutated = True

    # Phase A — bootstrap: install the port's plugins into the default home.
    for name in plugins:
        step = _plugin_step(["hermes"], name, ref, installed.get(name), source)
        if step:
            if step.tag == "plugin_force":
                steps.append(_snapshot_step(f"{home}/plugins", name))
            steps.append(step)
            mutated = True

    # Phase B — compose the fleet under substrate: openshell. `--provision-dry-run` renders
    # to --out AND prints the deterministic OpenShell provision plan on stdout.
    steps.append(Step(["hermes", "coworker", "compose", str(spec_path), "--out", out, "--provision-dry-run"], "compose"))

    # OpenShell worker-sandbox provisioning — SETUP prefix only (one sandbox create + one
    # sandbox ssh-config per served coworker). `sandbox create --policy policy-<role>.yaml`
    # binds and enforces the per-worker policy inline, so there is NO separate `openshell
    # policy set` step; the provision plan is the 15-line no-policy shape (5 create + 5
    # ssh-config + 5 delete). The
    # teardown suffix (sandbox delete) is reserved for rollback and never appears in the
    # install plan. Sandbox names mirror compose's <project>-<role> ssh_host. A profile can
    # exist without its sandbox, so _sandbox_exists is checked at apply time.
    project = spec.get("project") or "fleet"
    v01 = openshell_api(spec) == OPENSHELL_API_V01
    image = (spec.get("egress") or {}).get("sandbox_image") or (
        None if v01 else "localhost/hermes-openshell-sandbox:pinned")
    if v01:
        if not image:
            raise ValueError("openshell_api 0.1 requires egress.sandbox_image (a pullable registry ref)")
        # 0.1 has no built-in provider profiles and `sandbox create` never auto-creates a missing
        # provider non-interactively, so verify every bound provider exists BEFORE any create.
        # Inference is bound gateway-side (the hermes-gateway-agent pod), not on workers.
        needed = sorted({name for role in roles for name in _type_provider_names(spec, role)})
        if needed:
            steps.append(Step(_openshell_argv(spec, "provider", "list", "-o", "json"),
                              "provider_check", data={"providers": needed}))
        main_command = _main_command(spec)
        _legacy_seccomp().assert_command_not_a_tcp_server(main_command)
    for role in roles:
        sandbox = f"{project}-{role}"
        # OpenShell validates --policy on the broker host, so an explicit root selects the
        # host-mirrored render tree; unset keeps the gateway-internal render path.
        policy = (
            f"{policy_root}/render/{role}/policy-{role}.yaml"
            if policy_root
            else f"{out}/{role}/policy-{role}.yaml"
        )
        # --no-tty: an executed create must not open an interactive session. Providers bind at
        # create, the same set compose's provisioning plan prints.
        providers = [tok for name in _type_provider_names(spec, role) for tok in ("--provider", name)]
        if v01:
            # 0.1 (5e): --detach + a long-running main command (a trailing `true` would leave the
            # sandbox Completed); -o json so the executor reads the phase instead of a table.
            steps.append(Step(_openshell_argv(spec, "sandbox", "create", "--name", sandbox,
                                              "--from", image, "--policy", policy, *providers,
                                              "--detach", "-o", "json", "--", *main_command),
                              "provision_create",
                              data={"rendered_policy": f"{out}/{role}/policy-{role}.yaml",
                                    "openshell_api": OPENSHELL_API_V01}))
            steps.append(Step(_openshell_argv(spec, "sandbox", "ssh-config", sandbox),
                              "provision_sshconfig"))
            continue
        steps.append(Step(["openshell", "sandbox", "create", "--name", sandbox, "--from", image,
                           "--policy", policy, "--no-tty", *providers], "provision_create",
                          data={"rendered_policy": f"{out}/{role}/policy-{role}.yaml"}))
        steps.append(Step(["openshell", "sandbox", "ssh-config", sandbox], "provision_sshconfig"))

    # Install the five coworker profiles FROM the rendered distributions (never default).
    for role in roles:
        if role not in installed_profiles:
            steps.append(Step(["hermes", "profile", "install", f"{out}/{role}", "--name", role, "-y"], "profile_install"))
            mutated = True
        elif _profile_drifted(role, profile_digests):
            steps.append(Step(["hermes", "profile", "install", f"{out}/{role}", "--name", role, "--force", "-y"], "profile_force"))
            mutated = True

    # Per served profile x per plugin — distributions exclude plugins, so each served
    # profile needs the veto + compose plugins installed under its own home.
    for role in roles:
        scope = profile_plugins.get(role) or {}
        for name in plugins:
            step = _plugin_step(["hermes", "-p", role], name, ref, scope.get(name), source)
            if step:
                if step.tag == "plugin_force":
                    steps.append(_snapshot_step(f"{home}/profiles/{role}/plugins", name))
                steps.append(step)
                mutated = True

    # The multiplexer serves every live, unparked named profile (no allowlist since config v43),
    # and this home is an EXISTING sandbox whose profiles/ need not be fleet-only: park the rest.
    stray = list(home_state.get("unparked_non_fleet") or [])
    if stray:
        steps.append(Step(f"# park non-fleet profiles {', '.join(stray)} (gateway.parked; roster: {', '.join(roles)})",
                          "park", data={"roster": list(roles), "profiles": stray}))
        mutated = True

    # Managed fragment (profile_roles + expected_ssh_host) as a SEPARATE file.
    if not managed_installed:
        steps.append(Step(f"# write managed fragment (profile_roles, expected_ssh_host) -> {managed_dir}/config.yaml", "managed_write"))
        mutated = True
    elif not home_state.get("floor_marker"):
        # Installed before the floor marker existed: verify the fragment as it is and record the
        # marker, so a later deleted fragment is refused. The fragment is not changed.
        steps.append(Step(f"# verify the installed managed fragment {managed_dir}/config.yaml and record "
                          "the floor marker (fragment unchanged)", "marker_backfill"))

    # Non-managed default edit (already snapshotted in step 0). Prints the diff KEYS
    # (gateway.multiplex_*, plugins.enabled, plugins.entries.<name>.settings), separating the
    # OSH-F64.b single-authority deletions (inherited OneCLI state) from the set keys.
    if diff:
        set_keys = sorted(k for k, v in diff.items() if v is not _DELETE)
        del_keys = sorted(k for k, v in diff.items() if v is _DELETE)
        parts = []
        if set_keys:
            parts.append("set " + ", ".join(set_keys))
        if del_keys:
            parts.append("delete " + ", ".join(del_keys))
        steps.append(Step(f"# edit default config {home}/config.yaml: {'; '.join(parts)}", "default_edit"))
        mutated = True

    # Fleet rooms — one groups.create per declared room (the onboarding groups.create path,
    # __init__.py:758-774; not a compose output), each naming its configured name + members.
    # Emitted after compose, before restart; skipped for a room already present.
    if installed_rooms != "all":
        for rid, rmeta in (spec.get("rooms") or {}).items():
            if isinstance(installed_rooms, list) and rid in installed_rooms:
                continue
            rmeta = rmeta or {}
            name = rmeta.get("name", rid)
            members = rmeta.get("members") or []
            steps.append(Step(
                f"# groups.create room {rid} name={name!r} members=[{', '.join(members)}] "
                "(onboarding groups.create path, after compose and before the restart)",
                "rooms",
                data={"room_id": rid, "name": name, "members": list(members)},
            ))
            mutated = True

    # Wires from the spec, else its sibling wire manifest (skip any already present; edges are
    # undirected). That list is authoritative — the loop adds exactly those edges, no more.
    installed_edges = {frozenset(p) for p in installed_wires} if isinstance(installed_wires, list) else None
    for pair in _spec_wires(spec, spec_path):
        a, b = pair[0], pair[1]
        if installed_wires == "all":
            continue
        if installed_edges is not None and frozenset((a, b)) in installed_edges:
            continue
        steps.append(Step(["hermes", "wire", "add", a, b], "wire"))
        mutated = True

    # v0.22.5 resolves a route's relative script under the BOUND profile's scripts/, so each one is put
    # there after every profile (re)install, and an unresolvable one refuses before the restart.
    routed = _relative_script_routes(apply_config_diff(default_config, diff))
    if routed:
        steps.append(Step(f"# place webhook route scripts in each bound profile's scripts/ "
                          f"({', '.join(name for name, _script, _route in routed)})", "route_scripts"))

    # Restart via the shipped lifecycle command — only when something changed.
    if mutated:
        steps.append(Step(["hermes", "gateway", "restart"], "restart"))
    return steps


def render_transcript(steps: list[Step]) -> str:
    """Deterministic one-line-per-step transcript. hermes argv vectors are shlex-joined;
    action lines print verbatim. Byte-identical for the same (state, spec, ref)."""
    out = []
    for step in steps:
        cmd = step.command
        out.append(shlex.join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd))
    return "\n".join(out) + ("\n" if steps else "")


def _install_metadata(home: Path) -> dict[str, Any]:
    """The shared install-metadata sidecar Hermes writes at
    ``<home>/plugins/.install-metadata.json`` — a JSON object keyed by plugin name whose
    entries carry the pinned commit under ``revision`` (plugins_cmd.py:561-568,855-867)."""
    meta = home / "plugins" / ".install-metadata.json"
    if not meta.exists():
        return {}
    import json
    try:
        return json.loads(meta.read_text(encoding="utf-8-sig")) or {}
    except Exception:
        logger.debug("_install_metadata failed", exc_info=True)
        return {}


def _installed_revision(meta: dict[str, Any], name: str) -> Optional[str]:
    entry = meta.get(name)
    return entry.get("revision") if isinstance(entry, dict) else None


def _spec_wires(spec: dict[str, Any], spec_path: Any) -> list[list[str]]:
    """The wire pairs to install: the spec's ``wires`` when the key is present, else its sibling
    ``wire-manifest.txt``, whose every non-comment line must be ``hermes wire add <role> <role>``."""
    if "wires" in spec:
        return [[pair[0], pair[1]] for pair in (spec.get("wires") or [])]
    manifest = Path(spec_path).parent / _WIRE_MANIFEST if spec_path is not None else None
    if manifest is None or not manifest.is_file():
        return []
    roles = set(_coworker_roles(spec))
    pairs: list[list[str]] = []
    for lineno, raw in enumerate(manifest.read_text(encoding="utf-8-sig").split("\n"), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = []
        if (len(parts) != 5 or parts[:3] != ["hermes", "wire", "add"] or parts[3] == parts[4]
                or not {parts[3], parts[4]} <= roles):
            raise ValueError(f"{manifest}:{lineno}: expected `hermes wire add <role> <role>` naming two spec "
                             f"roles {sorted(roles)}, got {line!r}")
        pairs.append(parts[3:5])
    return pairs


def _edges_store_path(value: Any) -> Optional[str]:
    """``edges_db_path`` resolved the way nv-fleet-gates resolves it (``edges.resolve_db_path``): absolute
    unchanged, relative under the gateway's Hermes root. Applied here because this file is loaded by path and
    cannot import a sibling plugin."""
    if not value:
        return None
    if Path(str(value)).is_absolute():
        return str(value)
    try:
        from hermes_constants import get_default_hermes_root
        root = get_default_hermes_root()
    except ImportError:
        logger.warning("_edges_store_path: hermes_constants unavailable; root derived from the home", exc_info=True)
        home = _require_home()
        root = home.parent.parent if home.parent.name == "profiles" else home
    return str(root / str(value))


def _collect_wires(spec: dict[str, Any], spec_path: Any, default_config: dict[str, Any]) -> Optional[list[list[str]]]:
    """Existing wire edges in the store the install TARGETS (the spine's ``edges_db_path``, else the
    installed one), so a re-run skips edges already present there — never the edges of a store an older
    install named. Filesystem-only sqlite read of the ``edges`` table (from_profile, to_profile); None
    when the DB is absent or unreadable."""
    settings = (_spine_entries(spec, spec_path).get(_FLEET_GATES) or {}).get("settings") or {}
    target = settings.get("edges_db_path") if isinstance(settings, dict) else None
    if not target:
        _, target = _get_dotted(default_config, f"plugins.entries.{_FLEET_GATES}.settings.edges_db_path")
    db = _edges_store_path(target)
    if not db or not Path(db).exists():
        return None
    import sqlite3
    try:
        conn = sqlite3.connect(str(db))
        try:
            return [[a, b] for a, b in conn.execute("SELECT from_profile, to_profile FROM edges")]
        finally:
            conn.close()
    except Exception:
        logger.debug("_collect_wires failed", exc_info=True)
        return None


def _profile_dir(home: Path, role: str) -> Path:
    """Where ``hermes profile install --name <role>`` lands, mirroring
    profiles.get_profile_dir without importing hermes (plan mode is stdlib-only)."""
    return home / "profiles" / role


def _relative_script_routes(config: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """``(route name, script, route)`` for each webhook route whose ``script`` is home-relative (not
    absolute, ``~`` or variable-expanded, which name a path of the operator's own)."""
    webhook = (config.get("platforms") or {}).get("webhook") if isinstance(config.get("platforms"), dict) else None
    extra = webhook.get("extra") if isinstance(webhook, dict) else None
    routes = extra.get("routes") if isinstance(extra, dict) else None
    out = []
    for name, route in (routes or {}).items() if isinstance(routes, dict) else ():
        script = route.get("script") if isinstance(route, dict) else None
        if not isinstance(script, str) or not script.strip():
            continue
        raw = script.strip()
        if raw.startswith(("/", "~")) or "$" in raw or "%" in raw:
            continue
        out.append((str(name), raw, route))
    return out


def _route_script_copies(home: Path, out: Path, spec: dict[str, Any],
                         config: dict[str, Any]) -> list[tuple[Path, Path]]:
    """``(source, destination)`` per relative-script route, every route validated before any copy: the
    destination is ``<bound profile home>/scripts/<script>`` (the 0.22.5 resolver's root), the source the
    first of the render's ``<out>/<profile>/scripts``, the render's default ``scripts`` and the gateway
    root ``scripts`` that holds the file."""
    roles = _coworker_roles(spec)
    default_out = spec.get("default_profile", "default")
    copies = []
    for name, script, route in _relative_script_routes(config):
        profile = route.get("profile", "default")
        if not isinstance(profile, str) or not profile.strip():
            raise ValueError(f"webhook route {name!r} (script {script!r}) has profile {profile!r}, which binds no "
                             "profile; fix the route, then re-run (no restart was made)")
        profile = profile.strip()
        if ".." in Path(script).parts:
            raise ValueError(f"webhook route {name!r}: script {script!r} for profile {profile!r} has a '..' "
                             "component; route scripts must live under scripts/")
        if profile == "default":
            target_home = home
        elif profile in roles or (_PROFILE_ID_RE.match(profile) and (home / "profiles" / profile).is_dir()):
            target_home = _profile_dir(home, profile)
        else:
            raise ValueError(f"webhook route {name!r} (script {script!r}) is bound to profile {profile!r}, which "
                             "is neither default, a fleet role nor an installed profile; no restart was made")
        rendered = default_out if profile == "default" else profile
        roots = [out / rendered / "scripts", out / default_out / "scripts", home / "scripts"]
        dest_root = target_home / "scripts"
        dest = dest_root / script
        src_root = next((root for root in roots if (root / script).is_file()), None)
        if src_root is None:
            raise ValueError(f"webhook route {name!r}: script {script!r} for profile {profile!r} exists in none "
                             f"of {[str(r) for r in roots]}; no restart was made")
        source = src_root / script
        # A symlinked scripts/ entry could still point a copy at, or onto, a file outside its scripts root.
        for path, root in ((source, src_root), (dest, dest_root)):
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"webhook route {name!r}: script {script!r} resolves outside {root}")
        copies.append((source, dest))
    return copies


def _place_route_scripts(copies: list[tuple[Path, Path]]) -> None:
    import shutil
    for source, dest in copies:
        if dest.is_file() and dest.read_bytes() == source.read_bytes():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".osh-f64.tmp")
        shutil.copyfile(source, tmp)
        os.chmod(tmp, source.stat().st_mode & 0o7777)
        os.replace(tmp, dest)


# Mirrors hermes_constants._PROFILE_IDENTITY_MARKERS / PROFILE_ID_RE (plan mode never imports hermes).
_PROFILE_IDENTITY_MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _unparked_non_fleet(home: Path, roles: list[str]) -> list[str]:
    """Named profiles the multiplexer would serve that are not in the fleet roster: a live
    profile dir (valid id, an identity file, no tombstone) that is neither parked nor
    ``gateway.standalone`` — the same set ``hermes_cli.profiles.profiles_to_serve(True)``
    returns, minus default and the roster. The executor parks through the tag's own chokepoint;
    this only decides whether the plan carries the step."""
    root = home / "profiles"
    if not root.is_dir():
        return []
    out: list[str] = []
    for entry in sorted(root.iterdir()):
        name = entry.name
        if (not entry.is_dir() or name == "default" or name in roles or not _PROFILE_ID_RE.match(name)
                or (root / ".deleted" / name).exists() or (entry / "gateway.parked").exists()):
            continue
        if not any((entry / m).is_file() or (entry / m).is_symlink() for m in _PROFILE_IDENTITY_MARKERS):
            continue
        cfg = entry / "config.yaml"
        try:
            gw = ((yaml.safe_load(cfg.read_text(encoding="utf-8-sig")) or {}).get("gateway") or {}) if cfg.is_file() else {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
        except Exception:
            logger.debug("_unparked_non_fleet failed", exc_info=True)
            gw = {}
        standalone = gw.get("standalone") if isinstance(gw, dict) else None
        if (standalone.strip().lower() in ("1", "true", "yes", "on") if isinstance(standalone, str)
                else bool(standalone)):
            continue
        out.append(name)
    return out


def _managed_fleet_maps(spec: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """The nv-fleet-gates ``profile_roles`` and ``expected_ssh_host`` maps compose renders into
    the managed fragment for this spec: each served role → orchestrator|worker, and → its ssh
    alias ``openshell-<project>-<role>`` (compose's alias rule, computed without importing it)."""
    project = spec.get("project", "fleet")
    orchestrator = spec.get("orchestrator_profile", "orchestrator")
    roles = _coworker_roles(spec)
    return ({r: ("orchestrator" if r == orchestrator else "worker") for r in roles},
            {r: f"openshell-{project}-{r}" for r in roles})


def collect_home_state(spec: dict[str, Any], spec_path: Any) -> dict[str, Any]:
    """Build the installer's view of an EXISTING home from the filesystem only — no
    render, no hermes import — so the dry-run transcript is producible in a fresh
    sandbox before the plugin exists. Drift for profiles (``profile_digests``) is left
    unpopulated here; the apply path fills it after a render (see ``apply``)."""
    home = _require_home()
    managed_dir = _managed_dir()
    plugins = enabled_plugins(spec, spec_path)
    roles = _coworker_roles(spec)

    default_config: dict[str, Any] = {}
    cfg = home / "config.yaml"
    if cfg.exists():  # config-reader: ok — standalone installer edits the sandbox home's files by path
        default_config = yaml.safe_load(cfg.read_text(encoding="utf-8-sig")) or {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
    cfg_enabled = set(((default_config.get("plugins") or {}).get("enabled")) or [])

    home_meta = _install_metadata(home)
    installed: dict[str, dict[str, Any]] = {}
    for name in plugins:
        if (home / "plugins" / name).exists():
            installed[name] = {"ref": _installed_revision(home_meta, name), "enabled": name in cfg_enabled}

    legacy_snapshots = _legacy_snapshots(home / "plugins")
    profile_plugins: dict[str, dict[str, Any]] = {}
    present_profiles: list[str] = []
    for role in roles:
        pdir = _profile_dir(home, role)
        if not pdir.exists():
            continue
        present_profiles.append(role)
        legacy_snapshots += _legacy_snapshots(pdir / "plugins")
        pconf = pdir / "config.yaml"
        pcfg = yaml.safe_load(pconf.read_text(encoding="utf-8-sig")) or {} if pconf.exists() else {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
        penabled = set(((pcfg.get("plugins") or {}).get("enabled")) or [])
        pmeta = _install_metadata(pdir)
        scope: dict[str, Any] = {}
        for name in plugins:
            if (pdir / "plugins" / name).exists():
                scope[name] = {"ref": _installed_revision(pmeta, name), "enabled": name in penabled}
        profile_plugins[role] = scope

    managed_config: dict[str, Any] = {}
    mcfg = Path(managed_dir, "config.yaml") if managed_dir else None
    if mcfg and mcfg.exists():  # config-reader: ok — standalone installer edits the sandbox home's files by path
        managed_config = yaml.safe_load(mcfg.read_text(encoding="utf-8-sig")) or {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
    fleet_settings = (
        (((managed_config.get("plugins") or {}).get("entries") or {}).get(_FLEET_GATES) or {}).get("settings") or {}
    )
    # An existing FLEET-F62 (podman) managed fragment already carries profile_roles but NOT
    # the openshell expected_ssh_host; treating profile_roles alone as installed would skip
    # the OSH-F64 write and leave the ssh veto fail-closed. A managed fragment written by an
    # earlier build that dropped the GOV-F23 approval floor likewise must be repaired, so also
    # require the machine-wide approval keys present — else schedule managed_write to backfill.
    approvals_present = bool((managed_config.get("approvals") or {}).get("mode")) and bool(
        ((managed_config.get("security") or {}).get("approval") or {}).get("transport"))
    # §D6 (F64-P2): a fragment still lacking plugins.scan_on_install: false is NOT installed —
    # a re-run would plan a scanned `plugins install`/`--force` the DANGEROUS verdict refuses
    # (--force cannot override it), so the scan-guard write must be scheduled to backfill it.
    scan_guarded = ((managed_config.get("plugins") or {}).get("scan_on_install") is False)
    # A fragment from an older render (other roles, an old ssh host) is stale, not installed:
    # the fleet keys must EQUAL what this spec renders, else the veto checks the wrong map.
    want_roles, want_hosts = _managed_fleet_maps(spec)
    # A fragment from before the safety pins is not installed either: the re-run writes them.
    pins_present = all(
        found and type(value) is type(want) and value == want
        for dotted, want in _SAFETY_PINS.items()
        for found, value in [_get_dotted(managed_config, dotted)])
    managed_installed = (fleet_settings.get("profile_roles") == want_roles
                         and fleet_settings.get("expected_ssh_host") == want_hosts
                         and approvals_present
                         and scan_guarded
                         and pins_present)
    backup_present = (home / ("config.yaml" + _BACKUP_SUFFIX)).exists()  # config-reader: ok — standalone installer edits the sandbox home's files by path
    marker = _floor_marker_path(home)
    floor_marker = bool(marker is not None and (marker.is_file() or marker.is_symlink()))

    return {
        "default_config": default_config,
        "plugins": installed,
        "profile_plugins": profile_plugins,
        "profiles": present_profiles,
        "managed_config": managed_config,
        "managed_installed": managed_installed,
        "floor_marker": floor_marker,
        "legacy_snapshots": legacy_snapshots,
        "backup_present": backup_present,
        "wires": _collect_wires(spec, spec_path, default_config),
        "rooms": None,  # existence checked at execution via groups.state (idempotent)
        "unparked_non_fleet": _unparked_non_fleet(home, roles),
    }


def _remote_module():
    """The sibling ``remote.py`` (remote-gateway mode), loaded by path like this module."""
    import importlib.util
    path = Path(__file__).resolve().parent / "remote.py"
    mspec = importlib.util.spec_from_file_location("_osh_remote", path)
    mod = importlib.util.module_from_spec(mspec)
    mspec.loader.exec_module(mod)
    return mod


def _refuse_remote_mode(spec: dict[str, Any], openshell_mode: Optional[str] = None) -> None:
    """The entry points below are the LOCAL path (a local Docker gateway or the box lane).
    A spec or environment that selects ``openshell mode: remote`` must go through ``remote.py``,
    so a local run can never provision against the wrong gateway. ``openshell_mode`` is an
    explicit CLI choice and wins over env/spec (``local`` forces the local path)."""
    mode, source = _remote_module().resolve_mode(spec, None, openshell_mode)
    if mode != "local":
        raise ValueError(
            f"openshell mode is {mode!r} ({source}); this is the local installer path. Use "
            "`hermes coworker install-openshell --openshell-mode remote` or `installer.py ... "
            "--openshell-mode remote`")


def plan_text(spec_path: Any, ref: str, policy_root: Optional[str] = None, fork_source: Optional[str] = None,
              openshell_mode: Optional[str] = None) -> str:
    """The dry-run transcript. Read-only: the lane shape is validated and the fork-mirror work a real run
    would do is reported before the first plugin step, but nothing is fetched or written."""
    spec = load_spec(spec_path)
    _require_openshell(spec)
    _refuse_remote_mode(spec, openshell_mode)
    _ssh_lane(spec)
    state = collect_home_state(spec, spec_path)
    steps = build_plan(state, spec_path, ref, policy_root=policy_root)
    first = next((i for i, step in enumerate(steps) if step.tag in _PLUGIN_GIT_TAGS), None)
    if first is not None:
        line = _fork_preflight(_require_home(), ref, fork_source, fork_url=_plugin_git_url(_plugin_source(spec)),
                               plan_only=True)
        if line:
            steps.insert(first, Step(line, "fork_mirror"))
    return render_transcript(steps)


# --------------------------------------------------------------------------------------
# Apply path — the real run. All hermes work goes through subprocess (never an import),
# and every config mutation is a re-read + atomic deep-merge write that preserves
# unrelated operator keys.
# --------------------------------------------------------------------------------------

def _run(cmd: list[str], env: Optional[dict[str, str]] = None) -> None:
    import subprocess
    # stdin is closed: these are non-interactive hermes/openshell invocations, and a child left
    # attached to the parent's stdin can consume the apply driver's input (subprocess-stdin guard).
    subprocess.run(cmd, check=True, env=env, stdin=subprocess.DEVNULL)  # health: allow HX006 -- the install's own long steps (sandbox image pull, plugin install, fleet render) have no bounded duration; check=True halts apply on a failed step


_REFUSED_ENV_NAMES = ("HERMES_DASHBOARD_SESSION_TOKEN", "API_SERVER_KEY")


def _is_refused_secret_env(name: str) -> bool:
    # The NemoClaw `hermes` wrapper's [SECURITY] startup guard refuses a process whose env
    # carries raw secret-shaped names; the `gateway restart` child needs none of them.
    return name in _REFUSED_ENV_NAMES or name.endswith("_TOKEN_FILE")


def _gateway_restart_env() -> dict[str, str]:
    # Env for the `hermes gateway restart` child: os.environ minus the refused secret-shaped
    # names, so the wrapper guard does not refuse it. Scoping the child's inherited names does
    # NOT waive the core api_server API_SERVER_KEY guard — a gateway that actually enables
    # api_server still needs a strong key of its own.
    env = {k: v for k, v in os.environ.items() if not _is_refused_secret_env(k)}
    for name in _trust.NO_PROXY_NAMES:
        if env.get(name):
            env[name] = _trust.strip_bridge_no_proxy(env[name])
    return env


def _list_sandbox_names_v01(spec: Optional[dict[str, Any]] = None) -> list[str]:
    """0.1: every sandbox name via ``sandbox list -o json``, following ``next_page_token``
    (the JSON envelope is ``{"sandboxes": [...], "next_page_token": ""}``,
    crates/openshell-cli/src/output.rs:44-96). Never parses the table."""
    import json
    names: list[str] = []
    token = ""
    for _ in range(_LIST_PAGE_LIMIT):
        args = ["sandbox", "list", "-o", "json"]
        if token:
            args += ["--page-token", token]
        payload = json.loads(_run_capture(_openshell_argv(spec or {}, *args)) or "{}")
        if not isinstance(payload, dict):
            raise ValueError(f"unexpected `openshell sandbox list -o json` output: {payload!r}")
        for item in payload.get("sandboxes") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
        token = payload.get("next_page_token") or ""
        if not token:
            return names
    raise ValueError("openshell sandbox list: pagination did not terminate")


def _sandbox_exists_v01(name: str, spec: Optional[dict[str, Any]] = None) -> bool:
    return name in _list_sandbox_names_v01(spec)


def _wait_sandbox_gone_v01(name: str, spec: Optional[dict[str, Any]] = None) -> None:
    import time
    for _ in range(_DELETE_WAIT_POLLS):
        if not _sandbox_exists_v01(name, spec):
            return
        time.sleep(_DELETE_WAIT_INTERVAL_S)
    raise ValueError(f"{name}: sandbox still present after delete was accepted; not re-creating")


def _sandbox_phase_v01(name: str, create_stdout: str, spec: Optional[dict[str, Any]] = None) -> str:
    """The sandbox phase after ``create --detach -o json``. JSON is printed only on the Ready
    path (run.rs:1134-1140); a detached create of a main process that already exited returns
    rc 0 with NO JSON (run.rs:1190-1197), so fall back to ``sandbox get -o json``."""
    import json
    for text in (create_stdout, None):
        if text is None:
            text = _run_capture(_openshell_argv(spec or {}, "sandbox", "get", name, "-o", "json"))
        try:
            payload = json.loads(text) if text and text.strip() else None
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("phase"), str):
            return payload["phase"]
    return "Unknown"


def _check_providers_v01(cmd: list[str], step: Step, ctx: dict[str, Any]) -> None:
    import json
    needed = list((step.data or {}).get("providers") or [])
    present: list[str] = []
    token = ""
    for _ in range(_LIST_PAGE_LIMIT):
        argv = cmd + (["--page-token", token] if token else [])
        payload = json.loads(_run_capture(_openshell_argv(None, *argv[1:]), env=_openshell_env()) or "{}")
        for item in (payload.get("providers") or []) if isinstance(payload, dict) else []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                present.append(item["name"])
        token = (payload.get("next_page_token") or "") if isinstance(payload, dict) else ""
        if not token:
            break
    missing = [n for n in needed if n not in present]
    if missing:
        raise ValueError(
            f"OpenShell providers {missing} do not exist on the gateway. Import the provider profile "
            "and create the provider first (operator bootstrap: `openshell profile import -f ...` then "
            "`openshell provider create --name <n> --type <profile-id> --credential <ENV_NAME>`)")


def _sandbox_exists(name: str) -> bool:
    # Apply-time idempotence for provision_create, decoupled from profile-installed state:
    # whether an OpenShell worker sandbox is already provisioned, from the broker's
    # `openshell sandbox list` (first whitespace column is NAME; the NAME/CREATED/PHASE header's
    # first token never matches a <project>-<role> name). A failed listing raises (check=True)
    # so apply halts on an unknown broker state rather than creating over a live sandbox.
    import subprocess
    proc = subprocess.run(
        _openshell_argv(None, "sandbox", "list"), check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=_CAPTURE_TIMEOUT_S,
        env=_openshell_env(),
    )
    for line in _strip_ansi(proc.stdout).splitlines():
        parts = line.split()
        if parts and parts[0] == name:
            return True
    return False


def _atomic_write_yaml(path: Path, data: dict[str, Any]) -> None:
    # Resolve a symlinked config to its target so os.replace updates the target in place and
    # never detaches an operator's symlink into a plain file. Write the temp beside the target
    # (same directory) so os.replace stays an atomic same-filesystem rename.
    target = Path(os.path.realpath(path)) if path.is_symlink() else path
    tmp = target.with_suffix(target.suffix + ".osh-f64.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    # Preserve the existing config's permission bits and owner: os.replace adopts the temp
    # file's umask default and owner, which would silently widen a 0600 operator config to 0644
    # or hand a gateway-owned file to the installing user (root), so the gateway lost read access.
    if target.exists():
        _keep_owner_and_mode(tmp, target)
    os.replace(tmp, target)


def _keep_owner_and_mode(tmp: Path, target: Path, *, default_mode: Optional[int] = None) -> None:
    """Give ``tmp`` the mode and owner of the ``target`` it replaces (``default_mode`` for a new
    target). An owner this user cannot set refuses the write: the temp file is removed and the
    target is left as it is."""
    if not target.exists():
        if default_mode is not None:
            os.chmod(tmp, default_mode)
        return
    st = os.stat(target)
    os.chmod(tmp, st.st_mode & 0o777)
    if not hasattr(os, "chown"):
        return
    tst = os.stat(tmp)
    if (tst.st_uid, tst.st_gid) == (st.st_uid, st.st_gid):
        return
    try:
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"cannot keep the owner of {target} (uid {st.st_uid}, gid {st.st_gid}): {exc}; "
                         "run the install as that user or as root") from exc


def _digest(path: Path) -> Optional[str]:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _compute_profile_digests(spec_path: Any, ref: str, state: dict[str, Any]) -> dict[str, Any]:
    """Production drift detection: render the fleet to a temp dir and compare each
    already-present profile's config against the freshly-rendered one, so a drifted
    profile is planned with ``--force`` rather than silently left stale."""
    import tempfile
    _ = load_spec(spec_path)  # an unreadable or invalid spec fails here, before compose is shelled out
    home = _require_home()
    digests: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="osh-f64-drift-") as tmp:
        _run(["hermes", "coworker", "compose", str(spec_path), "--out", tmp])
        for role in state.get("profiles") or []:
            desired = _digest(Path(tmp) / role / "config.yaml")
            current = _digest(_profile_dir(home, role) / "config.yaml")
            digests[role] = {"current": current, "desired": desired}
    return digests


_CAPTURE_TIMEOUT_S = 60
_STATUS_POLLS = 3
_STATUS_POLL_INTERVAL_S = 2.0


def _run_capture(cmd: list[str], env: Optional[dict[str, str]] = None,
                 timeout: float = _CAPTURE_TIMEOUT_S) -> str:
    import subprocess
    proc = subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, timeout=timeout, env=env)
    return proc.stdout or ""


def _atomic_write_text(path: Path, text: str) -> None:
    # Text twin of _atomic_write_yaml (symlink target kept, mode kept); a new file is 0600
    # because OpenSSH refuses a config file other users can write.
    target = Path(os.path.realpath(path)) if path.is_symlink() else path
    tmp = target.with_name(target.name + ".osh-f64.tmp")
    tmp.write_text(text, encoding="utf-8")
    _keep_owner_and_mode(tmp, target, default_mode=0o600)
    os.replace(tmp, target)


_PROXY_LINE_RE = re.compile(r"(?im)^(?P<indent>[ \t]*)ProxyCommand(?:[ \t]*=[ \t]*|[ \t]+)(?P<prog>\S+)(?P<args>[^\n]*)$")


def _lane_proxy_commands(block: str, lane: Optional[dict[str, Any]]) -> str:
    """Every ``ProxyCommand openshell <args>`` in ``block`` rewritten to run the lane's shim, exactly the line
    the lane's own reapply writes, so a re-render never reverts an alias to an ``openshell`` no PATH holds."""
    if lane is None:
        return block

    def _sub(m: re.Match[str]) -> str:
        if m.group("prog").rsplit("/", 1)[-1] != "openshell":
            return m.group(0)
        args = m.group("args").strip()
        if "'" in args:
            raise ValueError(f"openshell rendered a ProxyCommand the lane line cannot quote: {m.group(0).strip()!r}")
        bundle = lane["bundle"]
        return (f"{m.group('indent')}ProxyCommand /bin/sh -c '. {bundle}/{lane['env_file']} && exec "
                f"{lane['interpreter']} {bundle}/{lane['shim']} {args}'")

    return _PROXY_LINE_RE.sub(_sub, block)


def _persist_ssh_config(sandbox: str, project: str, block: str,
                        spec: Optional[dict[str, Any]] = None) -> None:
    """Persist one sandbox's ``openshell sandbox ssh-config`` output into the gateway user's
    managed include ``~/.ssh/config.d/openshell-<project>.conf`` (one marker-delimited block per
    alias, replaced in place on a rerun), and make ``~/.ssh/config`` include it exactly once as
    its FIRST line — OpenSSH applies the first value it reads, so a later operator Host entry
    cannot shadow the alias. Every other line of the operator's config is kept. SGR codes are
    stripped and, under an ``ssh_lane``, each ProxyCommand runs through the lane."""
    block = _lane_proxy_commands(_strip_ansi(block), _ACTIVE_LANE.get())
    ssh_dir = Path(os.path.expanduser("~")) / ".ssh"
    inc_rel = f"config.d/openshell-{project}.conf"
    inc_path = ssh_dir / inc_rel
    inc_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    alias = _ssh_alias(sandbox, spec)
    if spec is not None and openshell_api(spec) == OPENSHELL_API_V01 and f"Host {alias}" not in block:
        raise ValueError(f"{sandbox}: ssh-config output does not declare Host {alias}; the rendered "
                         "terminal.ssh_host would not resolve")
    begin, end = f"# >>> {alias}", f"# <<< {alias}"
    new_block = f"{begin}\n{block.rstrip()}\n{end}\n"
    text = inc_path.read_text(encoding="utf-8-sig") if inc_path.exists() else ""
    pattern = re.compile(rf"(?ms)^{re.escape(begin)}\n.*?^{re.escape(end)}\n?")
    if pattern.search(text):
        text = pattern.sub(lambda _m: new_block, text, count=1)
    else:
        text = text + ("\n" if text and not text.endswith("\n") else "") + new_block
    _atomic_write_text(inc_path, text)
    main = ssh_dir / "config"
    lines = main.read_text(encoding="utf-8-sig").splitlines(keepends=True) if main.exists() else []
    include = f"Include {inc_rel}\n"

    def _is_ours(line: str) -> bool:
        # OpenSSH keywords are case-insensitive and may be separated from the value by `=`.
        parts = line.strip().replace("=", " ", 1).split()
        return len(parts) == 2 and parts[0].lower() == "include" and parts[1] == inc_rel

    kept = [ln for ln in lines if not _is_ours(ln)]
    if [include, *kept] != lines:
        _atomic_write_text(main, include + "".join(kept))


_DIGEST_VERB_ABSENT = "flag not allowed: policy digest"


def _mirror_bytes(bound: Path) -> Optional[bytes]:
    try:
        return bound.read_bytes()
    except OSError:
        return None


def _record_policy_digest(home: Path, sandbox: str) -> Path:
    return home / ".osh-f64" / "sandbox-policy" / f"{sandbox}.sha256"


def _rendered_policy(cmd: list[str], step: Step) -> tuple[str, Path, Path, bytes]:
    """The sandbox name, the rendered policy, the ``--policy`` path the create binds and the
    rendered bytes. A readable mirror must match the render byte for byte; a broker-only mirror
    (the broker's host-side root, absent from the gateway sandbox) requires broker verification."""
    name = cmd[cmd.index("--name") + 1]
    rendered = Path((step.data or {}).get("rendered_policy") or cmd[cmd.index("--policy") + 1])
    bound = Path(cmd[cmd.index("--policy") + 1])
    if not rendered.is_file():
        raise ValueError(f"{name}: rendered policy {rendered} is missing; run the compose step first")
    want = rendered.read_bytes()
    if bound != rendered and _mirror_bytes(bound) not in (None, want):
        raise ValueError(
            f"{name}: --policy {bound} does not match the rendered policy {rendered}; refresh the "
            "host mirror before installing (a stale mirror would bind an old policy)")
    return name, rendered, bound, want


def _broker_policy_digest(name: str, bound: Path) -> str:
    """The broker's sha256 of the host file it will bind (``openshell policy digest``). A deny,
    an unreadable file, an unknown verb or unparsable output refuses: an unverified mirror is
    never a pass."""
    import subprocess
    proc = subprocess.run(_openshell_argv(None, "policy", "digest", "--policy", str(bound)), check=False,
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, timeout=_CAPTURE_TIMEOUT_S, env=_openshell_env())
    stdout, stderr = _strip_ansi(proc.stdout), _strip_ansi(proc.stderr)
    # One sha256sum line for exactly the requested file; any other answer is not a verification.
    line = re.fullmatch(r"([0-9a-fA-F]{64}) [ *]" + re.escape(str(bound)) + r"\n?", stdout)
    if proc.returncode != 0 or line is None:
        if proc.returncode == 2 and not stdout and stderr.strip() == _DIGEST_VERB_ABSENT:
            raise ValueError(f"{name}: the broker does not offer `openshell policy digest` for --policy {bound}; "
                             "enable or allow it for this sandbox prefix (a rooted install needs it); "
                             "no sandbox was changed")
        reason = (stderr.strip().splitlines() or [f"unparsable output {stdout!r}"])[-1]
        raise ValueError(f"{name}: the broker could not verify --policy {bound} "
                         f"(exit {proc.returncode}: {reason}); a rooted install needs the host file's sha256 "
                         "from `openshell policy digest`; no sandbox was changed")
    return line.group(1).lower()


def _preflight_rooted_policies(steps: list[Step]) -> None:
    """Verify every rooted worker policy before the first sandbox operation, so a stale, missing
    or unverifiable host mirror refuses the whole install with nothing deleted, created or
    recorded. Readable mirrors are compared before broker digests; then the broker digests each
    host file and it must equal the render's."""
    import hashlib
    rooted = []
    for step in steps:
        name, _rendered, bound, want = _rendered_policy(list(step.command), step)
        rooted.append((name, bound, hashlib.sha256(want).hexdigest()))
    for name, bound, digest in rooted:
        got = _broker_policy_digest(name, bound)
        if got != digest:
            raise ValueError(f"{name}: host policy {bound} is stale (broker sha256 {got} != rendered "
                             f"{digest}); refresh the host mirror before installing")


def _provision_create(cmd: list[str], step: Step, ctx: dict[str, Any]) -> None:
    """Create a worker sandbox, or re-create it when the policy it was created with differs from
    the current render. The rendered policy's digest is recorded after each successful create; a
    sandbox with no record (an older install) counts as drifted. Under ``--policy-root`` the
    broker binds a host mirror the installer may not be able to read, so each create carries the
    render's digest for the broker's compare-at-bind, and a drifted sandbox is replaced in one
    broker call that refuses before its delete, never deleted first."""
    name = cmd[cmd.index("--name") + 1]
    v01 = (step.data or {}).get("openshell_api") == OPENSHELL_API_V01
    spec = ctx.get("spec") or {}
    if v01:
        if ctx.get("policy_root"):
            raise ValueError(f"{name}: --policy-root binds a broker host mirror (OpenShell 0.0.72); a 0.1 sandbox "
                             "is not created through it")
        main = cmd[cmd.index("--") + 1:] if "--" in cmd else []
        _legacy_seccomp().assert_command_not_a_tcp_server(main)
    exists = _sandbox_exists_v01(name, spec) if v01 else _sandbox_exists(name)
    name, rendered, bound, want = _rendered_policy(cmd, step)
    import hashlib
    digest = hashlib.sha256(want).hexdigest()
    record = _record_policy_digest(Path(ctx["home"]), name)
    if exists:
        recorded = record.read_text(encoding="utf-8-sig").strip() if record.is_file() else None
        if recorded == digest:
            return
    if v01:
        if exists:
            # 0.1 replace = delete (async ACCEPTED) + wait until gone + create.
            _run(_openshell_argv(spec, "sandbox", "delete", name), env=_openshell_env())
            _wait_sandbox_gone_v01(name, spec)
        # A 0.1 create waits for Ready (image pull + pod admission), so allow far longer than a
        # plain capture.
        created = _run_capture(_openshell_argv(None, *cmd[1:]), env=_openshell_env(), timeout=_V01_CREATE_TIMEOUT_S)
        phase = _sandbox_phase_v01(name, created, spec)
        if phase != "Ready":
            raise ValueError(f"{name}: sandbox create returned phase {phase!r}, expected 'Ready' "
                             "(a Completed/Error main process cannot serve ssh or exec)")
    elif ctx.get("policy_root") or bound != rendered:
        verb = "replace" if exists else "create"
        _run(_openshell_argv(None, "sandbox", verb, *cmd[3:], "--policy-sha256", digest), env=_openshell_env())
    else:
        if exists:
            _run(_openshell_argv(None, "sandbox", "delete", name), env=_openshell_env())
        _run(_openshell_argv(None, *cmd[1:]), env=_openshell_env())
    record.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(record, digest + "\n")


def _gateway_answered(status_stdout: str) -> bool:
    text = (status_stdout or "").lower()
    return "gateway is running" in text or "active (running)" in text


def _restart_gateway_detached(cmd: list[str], home: Path) -> None:
    """Run ``hermes gateway restart`` so the installer returns. Without a service manager the
    release restart runs the new gateway in the foreground of its own process, so the child is
    started in its own session (``setsid -f``, else ``start_new_session``) with stdin closed and
    output to a log; it outlives the installer as the gateway. Under a service manager the child
    restarts the service and exits. Either way the wait is bounded and the installer returns,
    reporting what it saw."""
    import shutil
    import subprocess
    import time
    env = _gateway_restart_env()
    log_path = home / "logs" / "osh-f64-restart.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        if shutil.which("setsid", path=env.get("PATH")):
            subprocess.run(["setsid", "-f", *cmd], check=True, stdin=subprocess.DEVNULL,
                           stdout=log, stderr=subprocess.STDOUT, env=env, timeout=_CAPTURE_TIMEOUT_S)
        else:
            # Without a service manager this child becomes the new gateway and must outlive the installer.
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             env=env, start_new_session=True)  # detached-spawn: ok — it is the gateway
    # The first poll waits one interval so a status answer is less likely to come from the
    # gateway being replaced; an answer is reported, not treated as proof of the new one.
    answered = False
    for _attempt in range(_STATUS_POLLS):
        time.sleep(_STATUS_POLL_INTERVAL_S)
        try:
            probe = subprocess.run(["hermes", "gateway", "status"], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   stdin=subprocess.DEVNULL, env=env, timeout=_CAPTURE_TIMEOUT_S, check=False)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError):
            continue
        if _gateway_answered(getattr(probe, "stdout", "")):
            answered = True
            break
    status = "a gateway answered" if answered else "no gateway answered within the poll budget"
    sys.stderr.write(f"[osh-f64] gateway restart launched detached (log {log_path}); {status}\n")


def _migrate_legacy_snapshots(snapshots: list[str]) -> None:
    """Move every legacy ``<plugins>/<name>.osh-f64.bak`` snapshot (and its plugins dir's
    ``.install-metadata.json.osh-f64.bak``) to that plugins dir's ``_snapshot_dir``. All
    destinations are checked before anything moves, and an existing destination refuses."""
    import shutil
    moves: list[tuple[Path, Path]] = []
    for raw in snapshots:
        src = Path(raw)
        if not src.is_dir():
            continue
        dest_dir = Path(_snapshot_dir(str(src.parent)))
        moves.append((src, dest_dir / src.name[: -len(_BACKUP_SUFFIX)]))
        side = src.parent / (_SIDECAR + _BACKUP_SUFFIX)
        if side.is_file() and (side, dest_dir / _SIDECAR) not in moves:
            moves.append((side, dest_dir / _SIDECAR))
    clashes = [str(dest) for _src, dest in moves if dest.exists()]
    if clashes:
        raise ValueError(f"refusing to migrate legacy plugin snapshots over existing {clashes}; "
                         "move or remove them by hand, then re-run")
    for src, dest in moves:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))


_FETCH_TIMEOUT_S = 900
_PLUGIN_GIT_TAGS = ("plugin_install", "plugin_force")


def _isolated_git_env() -> dict[str, str]:
    """The caller's env (proxy and CA kept) with no user/system git config, the way Hermes runs git."""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("GIT_CONFIG_") or k == "GIT_CONFIG_PARAMETERS")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0")
    return env


def _git(git: str, *args: str, env: Optional[dict[str, str]] = None, timeout: int = _CAPTURE_TIMEOUT_S):
    import subprocess
    try:
        return subprocess.run([git, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, env=env, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess([git, *args], 1, "", str(exc))


def _real_git(skip: Path) -> Optional[str]:
    """The first ``git`` on PATH that is a binary, not a ``#!`` wrapper (the image's own wrapper maps the
    fork URL to the sealed tree, so chaining onto it would shadow the installer's mapping)."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(entry or ".") / "git"
        try:
            if candidate.parent.resolve() == skip.resolve() or not (candidate.is_file() and os.access(candidate, os.X_OK)):
                continue
            with open(candidate, "rb") as fh:
                if fh.read(2) == b"#!":
                    continue
        except OSError:
            continue
        return str(candidate)
    return None


def _sealed_source(fork_url: str) -> Optional[str]:
    """Where the caller's git sends the fork URL when it is a local repository (the lane image maps it to a
    sealed, root-owned tree); None for a network URL, the path every install took before."""
    proc = _git("git", "ls-remote", "--get-url", fork_url)
    url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    path = url.removeprefix("file://")
    if not path or "://" in path or not Path(path).exists():
        return None
    return path


def _has_commit(git: str, repo: str, ref: str, *, bare: bool = False) -> bool:
    where = ["--git-dir", repo] if bare else ["-C", repo]
    return _git(git, "-c", f"safe.directory={repo}", *where, "cat-file", "-e", f"{ref}^{{commit}}",
                env=_isolated_git_env()).returncode == 0


def _git_dir(repo: str) -> Path:
    return Path(repo, ".git") if Path(repo, ".git").is_dir() else Path(repo)


def _fork_mirror_paths(home: Path) -> tuple[Path, Path]:
    base = home / "openshell"
    return base / "fork-mirror.git", base / "gitbin"


def _fork_preflight(home: Path, ref: str, fork_source: Optional[str], *, fork_url: str, plan_only: bool = False):
    """Resolve where ``hermes plugins install --ref <ref>`` will clone from. Returns None when the caller's
    git source already holds the ref (or is a network URL), else the installer-owned git dir to put first
    on PATH for the plugin steps — after building ``<home>/openshell/fork-mirror.git`` on the sealed tree's
    objects plus the ref fetched from ``fork_source``. ``plan_only`` returns the action line and writes or
    fetches nothing. A ref no source holds refuses, before any plugin install or sandbox step."""
    sealed = _sealed_source(fork_url)
    mirror, gitbin = _fork_mirror_paths(home)
    if sealed is None:
        return None
    real = _real_git(gitbin)
    if real is None:
        raise ValueError("no git binary found on PATH (only wrappers); the sealed plugin source cannot be bridged")
    if _has_commit(real, sealed, ref):
        return None
    # Userinfo can carry a token (`https://user:token@host/…`, scp-like `token@host:repo`): the refusal and the
    # plan line show the source without it.
    shown = re.sub(r"(?<=://)[^/\s]*@|^[^/@\s]+@(?=[^/:\s]+:)", "", fork_source) if fork_source else fork_source
    refusal = (f"--ref {ref} is not in the sealed plugin source {sealed} ({fork_url} resolves there)"
               + (f" and --fork-source {shown} does not hold it" if fork_source else
                  " and no --fork-source was given")
               + "; pass a --fork-source that holds it; no plugin was installed and no sandbox was changed")
    if plan_only:
        if not fork_source:
            return f"# fork mirror: apply will refuse: {refusal}"
        return (f"# fork mirror: {sealed} lacks {ref}; fetch it from {shown} into {mirror} and run every "
                f"plugin install with {gitbin} first on PATH")
    if not fork_source:
        raise ValueError(refusal)
    env = _isolated_git_env()
    gitdir = _git_dir(sealed)
    if not (mirror / "HEAD").is_file():
        mirror.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _git(real, "init", "--quiet", "--bare", str(mirror), env=env).returncode != 0:
            raise ValueError(f"could not create the fork mirror {mirror}")
    _write_if_changed(mirror / "objects" / "info" / "alternates", f"{gitdir / 'objects'}\n")
    if (gitdir / "shallow").is_file():
        _write_if_changed(mirror / "shallow", (gitdir / "shallow").read_text(encoding="utf-8-sig"))
    if _git(real, "--git-dir", str(mirror), "config", "uploadpack.allowAnySHA1InWant", "true", env=env).returncode:
        raise ValueError(f"could not configure the fork mirror {mirror}")
    sealed_head = _git(real, "-c", f"safe.directory={sealed}", "-C", sealed, "rev-parse", "HEAD", env=env).stdout.strip()
    if SHA40.match(sealed_head):
        # The sealed HEAD as a local ref lets the fetch negotiate from it, so only the delta is transferred.
        _git(real, "--git-dir", str(mirror), "update-ref", "refs/nv-install/sealed", sealed_head, env=env)
    tag = f"refs/tags/nv-install/{ref}"
    if not _has_commit(real, str(mirror), ref, bare=True):
        fetched = _git(real, "--git-dir", str(mirror), "fetch", "--quiet", "--no-tags", fork_source,
                       f"+{ref}:{tag}", env=env, timeout=_FETCH_TIMEOUT_S)
        if fetched.returncode != 0 or not _has_commit(real, str(mirror), ref, bare=True):
            raise ValueError(refusal)
    elif _git(real, "--git-dir", str(mirror), "update-ref", tag, ref, env=env).returncode != 0:
        raise ValueError(f"could not record {tag} in the fork mirror {mirror}")
    rewrite = [f"url.{mirror}.insteadOf={url}" for url in (fork_url, fork_url[: -len(".git")])]
    wrapper = gitbin / "git"
    gitbin.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_if_changed(wrapper, "#!/bin/sh\nexec " + " ".join(
        shlex.quote(tok) for tok in [real, "-c", rewrite[0], "-c", rewrite[1]]) + ' "$@"\n')
    os.chmod(wrapper, 0o700)
    return gitbin


def _write_if_changed(path: Path, text: str) -> None:
    if path.is_file() and path.read_text(encoding="utf-8-sig") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".osh-f64.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _plugin_git_env(gitbin: Path) -> dict[str, str]:
    return {**os.environ, "PATH": f"{gitbin}{os.pathsep}{os.environ.get('PATH', '')}"}


# health: allow CC -- one executor per plan step tag; each branch re-reads its file and writes it atomically, and the tag set is the planner's closed vocabulary
def _execute_step(step: Step, ctx: dict[str, Any]) -> None:
    tag = step.tag
    if isinstance(step.command, (list, tuple)):
        cmd = list(step.command)
        if tag == "provision_create":
            _provision_create(cmd, step, ctx)
            return
        if tag == "provision_sshconfig":
            sandbox = cmd[-1]
            project = (ctx.get("spec") or {}).get("project") or "fleet"
            _persist_ssh_config(sandbox, project, _run_capture(_openshell_argv(None, *cmd[1:]), env=_openshell_env()),
                                ctx.get("spec"))
            return
        if tag == "provider_check":
            _check_providers_v01(cmd, step, ctx)
            return
        if tag == "restart":
            _restart_gateway_detached(cmd, Path(ctx["home"]))
            return
        if tag in _PLUGIN_GIT_TAGS and ctx.get("plugin_gitbin"):
            _run(cmd, env=_plugin_git_env(ctx["plugin_gitbin"]))
            return
        if cmd and cmd[0] == "openshell":
            _run(_openshell_argv(None, *cmd[1:]), env=_openshell_env())
            return
        _run(cmd)
        return
    home = Path(ctx["home"])
    managed_dir = ctx.get("managed_dir") or ""
    if tag == "backup":  # health: allow HX011 -- the tag set is the planner's closed step vocabulary; each branch re-reads its file and writes it atomically
        import shutil
        home_cfg = home / "config.yaml"
        home_bak = home_cfg.with_suffix(home_cfg.suffix + _BACKUP_SUFFIX)
        if home_cfg.exists() and not home_bak.exists():  # config-reader: ok — standalone installer edits the sandbox home's files by path
            shutil.copy2(home_cfg, home_bak)  # config-reader: ok — standalone installer edits the sandbox home's files by path
        if managed_dir:
            # Record the managed config's ORIGINAL state before scan_guard_write creates/mutates
            # it: a .bak of its content, or an .absent marker when it did not exist — so rollback
            # never restores the installer's own §D6 scan-guard file (which would leave scanning
            # disabled) and instead deletes it to restore the original absence.
            mcfg = Path(managed_dir, "config.yaml")
            mbak = mcfg.with_suffix(mcfg.suffix + _BACKUP_SUFFIX)
            mabsent = mcfg.with_suffix(mcfg.suffix + _ABSENT_SUFFIX)
            if not mbak.exists() and not mabsent.exists():
                if mcfg.exists():  # config-reader: ok — standalone installer edits the sandbox home's files by path
                    shutil.copy2(mcfg, mbak)  # config-reader: ok — standalone installer edits the sandbox home's files by path
                else:
                    # Record absence even when the managed dir does not exist yet — scan_guard_write
                    # creates it next, so without the marker Phase B would snapshot that new file.
                    mabsent.parent.mkdir(parents=True, exist_ok=True)
                    mabsent.write_text("", encoding="utf-8")
    elif tag == "legacy_snapshot_migrate":
        _migrate_legacy_snapshots(list((step.data or {}).get("snapshots") or []))
    elif tag == "plugin_snapshot":
        import shutil
        payload = step.data or {}
        pdir = Path(payload.get("plugin_dir", ""))
        snap_dir = Path(payload.get("snapshot_dir") or _snapshot_dir(str(pdir.parent)))
        pbak = snap_dir / pdir.name
        if pdir.name and pdir.exists() and not pbak.exists():
            snap_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(pdir, pbak)
        side = Path(payload.get("sidecar", ""))
        sbak = snap_dir / side.name
        if payload.get("sidecar") and side.exists() and not sbak.exists():
            snap_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(side, sbak)
    elif tag == "default_edit":
        cfg_path = home / "config.yaml"
        current = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig")) or {} if cfg_path.exists() else {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
        _, diff, _ = default_config_diff(current, ctx["spec_path"], backup_present=True)
        _atomic_write_yaml(cfg_path, apply_config_diff(current, diff))
    elif tag == "scan_guard_write":
        managed_path = _managed_destination(ctx, "the §D6 scan guard")
        existing = yaml.safe_load(managed_path.read_text(encoding="utf-8-sig")) or {} if managed_path.exists() else {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        # Deep-merge just the guard so any pre-seeded operator managed keys survive; the durable
        # step-4 managed_write later folds in the full rendered fragment (which also carries it).
        _atomic_write_yaml(managed_path, managed_config_diff(existing, {"plugins": {"scan_on_install": False}}))
    elif tag == "managed_write":
        _publish_managed_fragment(_managed_destination(ctx, "the fleet-veto fragment"), ctx)
    elif tag == "marker_backfill":
        _backfill_floor_marker(_managed_destination(ctx, "the floor marker"), ctx)
    elif tag == "park":
        parker = ctx.get("parker")
        if parker is None:
            raise ValueError("non-fleet profiles cannot be parked: apply() was given no park dispatcher")
        parked = parker(list((step.data or {}).get("roster") or []))
        record = home / _PARKED_RECORD
        listed = record.read_text(encoding="utf-8-sig").split() if record.exists() else []
        new = [name for name in parked if name not in listed]
        if new:
            record.write_text("".join(f"{name}\n" for name in [*listed, *new]), encoding="utf-8")
    elif tag == "route_scripts":
        cfg_path = home / "config.yaml"
        current = yaml.safe_load(cfg_path.read_text(encoding="utf-8-sig")) or {} if cfg_path.exists() else {}  # config-reader: ok — standalone installer edits the sandbox home's files by path
        _place_route_scripts(_route_script_copies(home, Path(ctx["out"]), ctx["spec"], current))
    elif tag == "rooms":
        creator = ctx.get("room_creator")
        payload = step.data or {}
        if creator is None:
            raise ValueError(
                f"room {payload.get('room_id')!r} cannot be created: apply() was given no "
                "groups.create dispatcher"
            )
        creator(payload.get("room_id"), payload.get("name"), list(payload.get("members") or []))


def _apply_ctx(spec: dict[str, Any], spec_path: Any, room_creator=None, parker=None) -> dict[str, Any]:
    return {
        "home": str(_require_home()),
        "managed_dir": _managed_dir() or "",
        "out": _render_out_dir(),
        "spec": spec,
        "spec_path": spec_path,
        "room_creator": room_creator,
        "parker": parker,
        "plugin_gitbin": None,
    }


_MANAGED_TAGS = ("scan_guard_write", "managed_write", "marker_backfill")


def _managed_destination(ctx: dict[str, Any], what: str) -> Path:
    """The managed fragment's path. No resolvable managed dir refuses the step: the write would
    land in the cwd. The preflight runs the same check, so Phase A refuses before it changes the box."""
    managed_dir = ctx.get("managed_dir") or ""
    if not managed_dir:
        raise ValueError(
            "no managed-config dir resolved (HERMES_MANAGED_DIR unset and /etc/hermes "
            f"absent); refusing to write {what} to the cwd"
        )
    return Path(managed_dir, "config.yaml")


def _floor_marker_path(home: Any) -> Optional[Path]:
    """``<Hermes root>/.nv-fleet-managed-floor`` for ``home``; None when the root cannot be resolved."""
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root(home=home)) / _FLOOR_MARKER
    except Exception:
        logger.debug("floor marker path not resolved", exc_info=True)
        return None


def _hermes_root(ctx: dict[str, Any]) -> Path:
    """The Hermes root of the install's home (core's ``get_default_hermes_root``): the managed
    fragment applies to every profile under it, the root's own config.yaml included."""
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root(home=ctx["home"]))


def _refuse_raised_caps_on_target(ctx: dict[str, Any], replaced: Optional[list[str]] = None) -> None:
    """compose's cap refusal on the profiles already under the Hermes root: the managed fragment
    applies to every one of them. ``replaced`` (default: the profiles the plan (re)installs) are
    skipped, because the render replaces them; at publication they are installed, so it is empty."""
    if replaced is None:
        replaced = ctx.get("replaced_profiles") or []
    try:
        _load_compose().refuse_raised_caps_on_target(_hermes_root(ctx), replaced)
    except Exception as exc:
        raise ValueError(f"managed fragment not installed: {exc}") from exc


def _read_managed(path: Path) -> dict[str, Any]:
    """The installed managed fragment as a mapping ({} when absent). One that cannot be read,
    does not parse or is not a mapping refuses the install: the merge would drop it or fail."""
    if not path.exists():  # config-reader: ok — standalone installer edits the sandbox home's files by path
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))  # config-reader: ok — standalone installer edits the sandbox home's files by path
    except Exception as exc:
        raise ValueError(f"managed fragment not installed: the installed {path} cannot be read ({exc})") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"managed fragment not installed: the installed {path} is not a mapping")
    return data


def _refuse_lower_managed_cap(existing: dict[str, Any], path: Path) -> None:
    """A lower (or non-integer) cap already in the installed fragment: the merge would raise it."""
    try:
        _load_compose().refuse_lower_managed_cap(existing, f"the installed managed fragment {path}")
    except Exception as exc:
        raise ValueError(f"managed fragment not installed: {exc}") from exc


def _pins_mismatch(fragment: dict[str, Any], label: str) -> Optional[str]:
    for dotted, want in _SAFETY_PINS.items():
        found, value = _get_dotted(fragment, dotted)
        if not found or type(value) is not type(want) or value != want:
            return f"{label} does not pin {dotted}: {want!r} (it reads {value if found else None!r})"
    return None


def _gateway_uid(ctx: dict[str, Any]) -> Optional[int]:
    """The uid the gateway runs as: the owner of the Hermes root it serves (None when unknown)."""
    try:
        return os.stat(_hermes_root(ctx)).st_uid
    except (OSError, AttributeError):
        return None


def _gateway_identity(uid: int) -> tuple[int, int, list[int]]:
    """The gateway user's uid, primary gid and groups, proven by its passwd entry and the group
    database. No group is ever guessed (not the Hermes root's group either): a uid with no passwd
    entry, or groups that cannot be read, raise ValueError and the check fails closed. (The
    installer has no gateway launch config that names a uid or gid, so the user database is the
    one proof.)"""
    who = f"the gateway's user (uid {uid}, the owner of the Hermes root)"
    try:
        import pwd
        entry = pwd.getpwuid(uid)
    except (ImportError, KeyError) as exc:
        raise ValueError(f"{who} has no passwd entry, so its gid and groups cannot be proven ({exc})") from exc
    try:
        groups = os.getgrouplist(entry.pw_name, entry.pw_gid)
    except (AttributeError, OSError) as exc:
        raise ValueError(f"{who} is {entry.pw_name!r}, but its groups cannot be proven "
                         f"({type(exc).__name__}: {exc})") from exc
    return uid, entry.pw_gid, sorted(set(groups) | {entry.pw_gid})


def _read_as(path: Path, uid: int, gid: int, groups: list[int]) -> Optional[str]:
    """Open ``path`` as given (the configured path, not its resolution: every dir on the way,
    symlinks included, is walked by the kernel) in a child process running as ``uid``, ``gid``
    and ``groups``, and read one byte. None when it reads; else the reason."""
    import shutil
    import subprocess
    reader = shutil.which("head", path="/usr/bin:/bin")
    argv = [reader, "-c", "1", "--", str(path)] if reader else [
        sys.executable, "-I", "-S", "-c", "import sys; open(sys.argv[1], 'rb').read(1)", str(path)]
    switch: dict[str, Any] = {}
    if uid != os.geteuid():  # windows-footgun: ok — only reached where os.geteuid exists (see _verify_managed_floor)
        switch = {"user": uid, "group": gid, "extra_groups": list(groups)}
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True, cwd="/", timeout=30,
                              env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, check=False, **switch)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the read check could not run as uid {uid} ({type(exc).__name__}: {exc})"
    if proc.returncode != 0:
        return (proc.stderr or "").strip() or f"the read check exited {proc.returncode}"
    return None


def _verify_managed_floor(ctx: dict[str, Any], managed_path: Path) -> None:
    """After the managed write: Hermes' own strict reader, as this user, must read the fragment
    and find both safety pins, under a config backend that applies it; and the gateway's user
    (the owner of the Hermes root), when it is another user, must read the configured path too:
    a child process running as that user and its groups opens it (root only can switch users,
    so another installing user is refused)."""
    try:
        from hermes_cli.managed_scope import invalidate_managed_cache
        invalidate_managed_cache()
        reason = _load_compose().managed_policy_refusal(require_pins=True, hermes_root=_hermes_root(ctx))
    except Exception as exc:  # fail closed: a check that cannot run fails the install
        logger.warning("managed fragment read-back failed", exc_info=True)
        reason = f"the check failed ({type(exc).__name__}: {exc})"
    if not reason and hasattr(os, "geteuid"):
        uid = _gateway_uid(ctx)
        euid = os.geteuid()  # windows-footgun: ok — gated by hasattr(os, "geteuid") above
        if uid is None:
            reason = "the gateway's user (the owner of the Hermes root) cannot be determined"
        elif uid != euid and euid != 0:
            reason = (f"the gateway's user (uid {uid}, the owner of the Hermes root) is not this user, and "
                      "only root can check that it reads the fragment; run the install as that user or as root")
        elif uid != euid:
            try:
                ident = _gateway_identity(uid)
            except ValueError as exc:
                reason = str(exc)
            else:
                failed = _read_as(managed_path, *ident)
                if failed:
                    reason = (f"the gateway's user (uid {uid}, the owner of the Hermes root) cannot read "
                              f"{managed_path}: {failed}")
    if reason:
        raise ValueError(f"managed fragment written but not in force: {reason}")


_ACL_XATTR = "system.posix_acl_access"


def _copy_acl(src: Path, dst: Path) -> None:
    """Give ``dst`` the POSIX access ACL of ``src`` (Linux xattr), so a reader the ACL admits still
    reads the replacement. When ``src`` has none, an ACL that ``dst`` inherited from the
    directory's default ACL is removed and ``src``'s mode is set again (under an ACL, chmod set
    the mask, not the group bits), so the replacement grants what the prior file granted."""
    import errno
    if not hasattr(os, "listxattr"):
        return
    try:
        names = os.listxattr(src)
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):  # no xattrs on this filesystem: no ACL
            return
        raise
    if _ACL_XATTR in names:
        os.setxattr(dst, _ACL_XATTR, os.getxattr(src, _ACL_XATTR))
        return
    if _ACL_XATTR in os.listxattr(dst):
        os.removexattr(dst, _ACL_XATTR)
    os.chmod(dst, os.stat(src).st_mode & 0o777)


_AT_FDCWD = -100
_RENAME_EXCHANGE = 2


def _renameat2() -> Any:
    """libc's ``renameat2`` (Linux), or None where there is none."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (ImportError, OSError, AttributeError):
        return None
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    return fn


def _exchange_files(a: Path, b: Path) -> None:
    """Swap the names ``a`` and ``b`` in one atomic step (renameat2 RENAME_EXCHANGE); each inode
    keeps its bytes, owner, mode and ACL. OSError when this system or filesystem cannot."""
    import ctypes
    import errno
    fn = _renameat2()
    if fn is None:
        raise OSError(errno.ENOSYS, "renameat2 (RENAME_EXCHANGE) is not available here")
    if fn(_AT_FDCWD, os.fsencode(a), _AT_FDCWD, os.fsencode(b), _RENAME_EXCHANGE) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(a), None, str(b))


def _replace_keeping_prior(managed_path: Path, data: dict[str, Any]) -> tuple[Path, Optional[Path]]:
    """Publish ``data`` at ``managed_path``. A symlinked path is resolved once and its target is
    written, so the link stays. The prior file is kept as its own inode (bytes, owner, mode, ACL)
    under the backup name: a same-directory hard link; or, on a filesystem with no hard links, the
    new file is staged at the backup name and swapped with the prior one in one atomic exchange
    (renameat2 RENAME_EXCHANGE). With neither, the update is refused before the file changes. The
    staged file gets the prior owner, mode and ACL. Returns the written target and the backup
    (None when there was no prior file)."""
    target = Path(os.path.realpath(managed_path)) if managed_path.is_symlink() else managed_path
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + ".osh-f64.prev")
    backup.unlink(missing_ok=True)
    prior = target.exists()
    no_link: Optional[OSError] = None
    if prior:
        try:
            os.link(target, backup)
        except OSError as exc:  # no hard links here: stage at the backup name and exchange
            no_link = exc
    stage = backup if no_link is not None else target.with_name(target.name + ".osh-f64.tmp")
    try:
        stage.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        if prior:
            _keep_owner_and_mode(stage, target)
            try:
                _copy_acl(target, stage)
            except OSError as exc:
                raise ValueError(f"managed fragment not installed: cannot keep the ACL of {target} ({exc})") from exc
        if no_link is not None:
            try:
                _exchange_files(stage, target)
            except OSError as exc:
                raise ValueError(f"managed fragment not installed: cannot keep the installed {target}: "
                                 f"no hard link ({no_link}) and no atomic exchange ({exc})") from exc
        else:
            os.replace(stage, target)
    except BaseException:
        stage.unlink(missing_ok=True)
        if prior and no_link is None:
            backup.unlink(missing_ok=True)
        raise
    return target, (backup if prior else None)


def _restore_prior(target: Path, backup: Optional[Path]) -> None:
    """Put the prior file back at ``target``: its own inode from the backup, or no file."""
    if backup is None:
        target.unlink(missing_ok=True)
    else:
        os.replace(backup, target)


def _write_floor_marker(ctx: dict[str, Any], managed_path: Path) -> None:
    """Record in the Hermes root that the fleet's managed fragment is installed, so a fragment
    later deleted or truncated still reads as a fleet that lost its floor."""
    import json
    marker = _hermes_root(ctx) / _FLOOR_MARKER
    _atomic_write_text(marker, json.dumps({"managed_config": str(managed_path)}, indent=2) + "\n")
    os.chmod(marker, 0o644)


def _publish_managed_fragment(managed_path: Path, ctx: dict[str, Any]) -> None:
    """The managed write. Everything is checked before the file changes: the profiles under the
    Hermes root (all of them, since the plan's installs have run), a lower cap in the installed
    fragment, and both pins in the render and in the merged result. After the write Hermes'
    strict reader and the gateway's user must read it back and the floor marker is written; if
    not, the prior file (its own inode, or its absence) is restored."""
    render_path = Path(ctx["out"]) / _RENDERED_MANAGED
    rendered = _read_managed(render_path)
    existing = _read_managed(managed_path)
    _refuse_raised_caps_on_target(ctx, replaced=[])
    _refuse_lower_managed_cap(existing, managed_path)
    candidate = managed_config_diff(existing, rendered)
    for fragment, label in ((rendered, f"the render's managed fragment {render_path}"),
                            (candidate, f"the merged managed fragment for {managed_path}")):
        reason = _pins_mismatch(fragment, label)
        if reason:
            raise ValueError(f"managed fragment not installed: {reason}")
    target, backup = _replace_keeping_prior(managed_path, candidate)
    try:
        _verify_managed_floor(ctx, managed_path)
        _write_floor_marker(ctx, managed_path)
    except BaseException:
        _restore_prior(target, backup)
        try:
            from hermes_cli.managed_scope import invalidate_managed_cache
            invalidate_managed_cache()
        except Exception:
            logger.debug("managed cache invalidate after restore failed", exc_info=True)
        raise
    if backup is not None:
        backup.unlink(missing_ok=True)


def _backfill_floor_marker(managed_path: Path, ctx: dict[str, Any]) -> None:
    """A box whose managed fragment already carries the pins (installed before the floor marker
    existed) plans no managed write. Verify the installed fragment as the write does (strict
    read-back with both pins, the gateway's user reads it) and record the marker; the fragment
    is not changed."""
    _verify_managed_floor(ctx, managed_path)
    _write_floor_marker(ctx, managed_path)


def _preflight_managed_floor(steps: list[Step], ctx: dict[str, Any]) -> None:
    """The fleet relies on the managed fragment (safety pins, approval floor, role map). Refuse an
    install under a config backend that does not apply the managed scope (core then reads it as
    empty), an install whose HERMES_HOME is a named profile home rather than the Hermes root, and,
    when the plan writes the fragment, a profile under the root whose cap the managed one would
    raise, or a lower cap already in the installed fragment."""
    try:
        from hermes_cli.config_backend import get_config_backend
        backend = get_config_backend()
        honored = backend.honors_managed_config()
    except Exception as exc:
        raise ValueError(f"cannot tell whether the config backend applies the managed fragment: {exc}") from exc
    if not honored:
        raise ValueError(
            f"the config backend {getattr(backend, 'name', type(backend).__name__)!r} does not apply the "
            "managed fragment; the fleet's safety pins and approval floor would not hold. Install with the "
            "file config backend")
    root = _hermes_root(ctx)
    if Path(ctx["home"]).resolve() != root.resolve():
        raise ValueError(
            f"HERMES_HOME {ctx['home']} is a named profile home; the fleet install edits the Hermes root "
            f"{root} (its config, profiles and the machine-wide managed fragment). Set HERMES_HOME to {root}")
    ctx["replaced_profiles"] = [
        step.command[step.command.index("--name") + 1] for step in steps
        if step.tag in ("profile_install", "profile_force") and isinstance(step.command, list)
        and "--name" in step.command]
    if any(step.tag in _MANAGED_TAGS for step in steps):
        _managed_destination(ctx, "the managed fragment")
    if any(step.tag == "managed_write" for step in steps):
        _refuse_raised_caps_on_target(ctx)
        path = _managed_destination(ctx, "the fleet-veto fragment")
        _refuse_lower_managed_cap(_read_managed(path), path)


def _dry_validate_phase_b(steps: list[Step], ctx: dict[str, Any]) -> None:
    """Phase A changes the box (backup, scan guard, plugin installs) before Phase B composes and
    installs. Run Phase B's refusals first: the full plan's managed-floor preflight (with the
    profiles Phase B will replace), then a render of the spec into a temp dir with the staged
    compose module, which refuses a declared cap the pin would raise."""
    import tempfile
    _preflight_managed_floor(steps, ctx)
    with tempfile.TemporaryDirectory(prefix="osh-f64-dry-render-") as tmp:
        try:
            _load_compose().compose(str(ctx["spec_path"]), tmp)
        except Exception as exc:
            raise ValueError(f"the spec does not render, so Phase B would refuse it: {exc}") from exc


def _preflight_install(steps: list[Step], ctx: dict[str, Any], ref: str,
                       fork_source: Optional[str]) -> Optional[dict[str, Any]]:
    """Refusals that must precede every executed step: a config backend that ignores the managed
    fragment or a profile cap it would raise (``_preflight_managed_floor``), an incomplete lane bundle,
    and a ``--ref`` no plugin source holds (checked only when a plugin is (re)installed). Sets the plugin
    steps' git dir and returns the admitted lane."""
    _preflight_managed_floor(steps, ctx)
    lane = _ssh_lane(ctx["spec"])
    _preflight_ssh_lane(lane)
    if any(step.tag in _PLUGIN_GIT_TAGS for step in steps):
        ctx["plugin_gitbin"] = _fork_preflight(Path(ctx["home"]), ref, fork_source,
                                               fork_url=_plugin_git_url(_plugin_source(ctx["spec"])))
    return lane


def apply(spec_path: Any, ref: str, *, room_creator=None, room_exists=None, parker=None, policy_root=None,
          fork_source: Optional[str] = None, openshell_mode: Optional[str] = None) -> None:
    """Execute the full plan. ``room_creator(room_id, name, members)`` performs the
    onboarding ``groups.create`` against the live gateway and ``room_exists(room_id)``
    reports whether a room is already present; the caller (the CLI subaction) injects both
    (the pure planner stays decoupled from the RPC seam). Existing rooms are dropped from
    the plan so a fully-installed home plans no room step and no gateway restart."""
    spec = load_spec(spec_path)
    _require_openshell(spec)
    _refuse_remote_mode(spec, openshell_mode)
    state = collect_home_state(spec, spec_path)
    # Drift detection needs `coworker compose`, so only when a coworker is already present.
    if state.get("profiles"):
        try:
            state["profile_digests"] = _compute_profile_digests(spec_path, ref, state)
        except Exception as exc:  # a failed drift probe must not abort a valid install
            logger.debug("drift probe failed", exc_info=True)
            sys.stderr.write(f"[osh-f64] drift probe skipped: {exc}\n")
    if room_exists is not None:
        spec_rooms = list((spec.get("rooms") or {}).keys())
        present = [rid for rid in spec_rooms if room_exists(rid)]
        state["rooms"] = "all" if spec_rooms and len(present) == len(spec_rooms) else present
    ctx = _apply_ctx(spec, spec_path, room_creator=room_creator, parker=parker)
    ctx["policy_root"] = bool(policy_root)
    steps = build_plan(state, spec_path, ref, policy_root=policy_root)
    token = _ACTIVE_LANE.set(_preflight_install(steps, ctx, ref, fork_source))
    try:
        creates = [step for step in steps if step.tag == "provision_create"]
        for step in steps:
            if policy_root and creates and step is creates[0]:
                _preflight_rooted_policies(creates)
            _execute_step(step, ctx)
    finally:
        _ACTIVE_LANE.reset(token)


def phase_a(spec_path: Any, ref: str, *, fork_source: Optional[str] = None,
            openshell_mode: Optional[str] = None, _allow_remote: bool = False) -> None:
    """Bootstrap phase: move any legacy in-scan plugin snapshot out of the plugins dir (it
    would shadow the bootstrap install), then back up the ORIGINAL config (a ``plugins install --enable``
    rewrites config.yaml, so a later backup would capture a mutated file), THEN write the
    §D6 scan guard (``plugins.scan_on_install: false``) into the managed config so the
    first-party fleet plugins install offline without the scanner's DANGEROUS verdict
    (which ``--force`` cannot override), THEN install the port's plugins into the default
    home so ``hermes coworker`` exists for Phase B. Idempotent — a re-run skips all three.
    Order is fixed by ``build_plan`` (legacy_snapshot_migrate -> backup -> scan_guard_write ->
    plugin installs)."""
    spec = load_spec(spec_path)
    _require_openshell(spec)
    # Phase A is broker-free; remote.phase_a runs its own remote checks and then reuses it.
    if not _allow_remote:
        _refuse_remote_mode(spec, openshell_mode)
    state = collect_home_state(spec, spec_path)
    ctx = _apply_ctx(spec, spec_path)
    default_plugins_dir = Path(str(_require_home())) / "plugins"
    selected = []
    full = build_plan(state, spec_path, ref)
    for step in full:
        is_bootstrap_plugin = (
            step.tag in ("plugin_install", "plugin_force", "plugin_enable")
            and isinstance(step.command, list) and "-p" not in step.command
        )
        # The snapshot that guards a bootstrap --force targets the DEFAULT home
        # ({home}/plugins/<name>) — identify it structurally (its parent is {home}/plugins),
        # not by a "/profiles/" substring, which would misfire when HERMES_HOME itself sits
        # under a directory named "profiles". Run it too, or a Phase-A force would overwrite
        # a drifted plugin without the rollback snapshot.
        is_bootstrap_snapshot = (
            step.tag == "plugin_snapshot"
            and Path((step.data or {}).get("plugin_dir", "")).parent == default_plugins_dir
        )
        if (step.tag in ("legacy_snapshot_migrate", "backup", "scan_guard_write")
                or is_bootstrap_plugin or is_bootstrap_snapshot):
            selected.append(step)
    _dry_validate_phase_b(full, ctx)
    token = _ACTIVE_LANE.set(_preflight_install(selected, ctx, ref, fork_source))
    try:
        for step in selected:
            _execute_step(step, ctx)
    finally:
        _ACTIVE_LANE.reset(token)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="osh-f64-installer")
    sub = parser.add_subparsers(dest="mode", required=True)
    remote = _remote_module()
    for mode in ("plan", "apply", "phase-a"):
        p = sub.add_parser(mode)
        p.add_argument("--spec", required=True)
        p.add_argument("--ref", required=True)
        if mode in ("plan", "apply"):
            p.add_argument(
                "--policy-root", default=None,
                help="Host dir the OpenShell broker validates worker --policy paths under; "
                     "rebases each provision-create --policy to <root>/render/<role>/policy-<role>.yaml "
                     "(default: the gateway-internal render path)",
            )
        p.add_argument(
            "--fork-source", default=None,
            help="Git URL or path that holds --ref when the plugin source git resolves to (a sealed fork) "
                 "does not; plugin installs then clone through an installer-owned mirror under HERMES_HOME",
        )
        # Remote-gateway mode selection (default local = the unchanged path below).
        remote.add_cli_args(p)
    ns = parser.parse_args(argv)
    if not SHA40.match(ns.ref):
        parser.error("--ref must be a full 40-character commit SHA")
    spec = load_spec(ns.spec)
    try:
        rcfg = remote.resolve_config(spec, overrides=remote.overrides_from_args(ns))
    except ValueError as exc:
        sys.stderr.write(f"openshell mode refused: {exc}\n")
        return 2
    if rcfg["mode"] == remote.MODE_REMOTE:
        if getattr(ns, "policy_root", None):
            parser.error("--policy-root is a box-lane option and does not apply to --openshell-mode remote")
        if getattr(ns, "fork_source", None):
            parser.error("--fork-source is a box-lane option and does not apply to --openshell-mode remote")
        try:
            if ns.mode == "plan":
                sys.stdout.write(remote.plan_text(ns.spec, ns.ref, rcfg, inst=sys.modules.get(__name__) or _self_ns()))
            elif ns.mode == "apply":
                remote.apply(ns.spec, ns.ref, rcfg, inst=sys.modules.get(__name__) or _self_ns())
            else:
                remote.phase_a(ns.spec, ns.ref, rcfg, inst=sys.modules.get(__name__) or _self_ns())
        except remote.RemoteConfigError as exc:
            sys.stderr.write(f"remote mode refused: {exc}\n")
            return 2
        return 0
    # Local path. An explicit "local" from the CLI is forwarded so env/spec cannot flip it.
    local = "local" if getattr(ns, "openshell_mode", None) == "local" else None
    if ns.mode == "plan":
        sys.stdout.write(plan_text(ns.spec, ns.ref, policy_root=getattr(ns, "policy_root", None),
                                   fork_source=ns.fork_source, openshell_mode=local))
    elif ns.mode == "apply":
        apply(ns.spec, ns.ref, policy_root=getattr(ns, "policy_root", None), fork_source=ns.fork_source,
              openshell_mode=local)
    elif ns.mode == "phase-a":
        phase_a(ns.spec, ns.ref, fork_source=ns.fork_source, openshell_mode=local)
    return 0


def _self_ns():
    """This module's namespace as an object, for when it was loaded by path without a
    ``sys.modules`` entry (the remote layer calls back into the planner through it)."""
    import types
    return types.SimpleNamespace(**globals())


if __name__ == "__main__":
    raise SystemExit(main())
