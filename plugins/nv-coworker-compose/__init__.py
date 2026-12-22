"""nv-coworker-compose — render Hermes coworker-type profile distributions from a
coworker-types.yaml lego spec and onboard them into a Bot-Mode gateway.

The onboarding functions and the gateway transport they use are defined together
in this package module so the transport is a single swappable surface: every
gateway effect (profiles.create / profiles.configure / session.* / groups.*)
flows through the one ``_dispatch_rpc`` seam, and the read-only liveness check
through ``_gateway_preflight`` → ``_ws_probe``. That keeps the coupling to
``tui_gateway.server`` (an internal callable, not documented PluginContext API)
confined to a single function that can be replaced if that surface moves.

``_dispatch_rpc`` chooses the transport: only the in-process gateway TOOL calls
``tui_gateway.server.handle_request`` directly; the standalone CLI verb carries
an explicit ``--gateway-url`` option, while the ``/onboard-coworker`` slash
command takes the equivalent positional URL (?token/?ticket credential). Both
route to an authenticated WebSocket bound once, after a read-only liveness
preflight, and reused for the whole onboarding so a single-use ticket is not
spent twice.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import contextvars
import errno
import hashlib
import itertools
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, urlparse, urlunparse

from hermes_cli.profiles import get_active_profile_name, get_profile_dir
from utils import is_truthy_value

from .compose import (
    WIKI_MOUNT,
    _SELF_PLUGIN,
    CompositionError,
    _resolve_substrate,
    _safe_name,
    build_provision_plan,
    compose,
    load_spec,
    managed_policy_refusal,
    park_non_fleet_profiles,
)
from .tools import CREATE_AGENT_SCHEMA, ONBOARD_COWORKER_SCHEMA, ONBOARD_PROJECT_SCHEMA

logger = logging.getLogger(__name__)

# Canonical Bot Chat session title (tools/bot_mode_probe.py:41).
BOT_CHAT_TITLE = "Bot Chat"

_TOOLSET = "coworker_admin"
_CLONE_PREFIX = "nv_onboard_clone_"

# tui_gateway hosted-room error code for an absent room (tui_gateway/methods_groups.py:559).
_ROOM_NOT_FOUND_CODE = 4114

_rpc_ids = itertools.count(1)

# Bound {"url", "requester"} while a URL (CLI or slash) onboarding is active;
# None for the in-process gateway-tool path. Both this and _pending_ws_requester
# are ContextVars so concurrent onboards (e.g. two slash calls dispatched via
# asyncio.to_thread) never exchange authenticated connections or tickets.
_standalone_ctx: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "nv_coworker_standalone_ctx", default=None
)

# A WebSocket requester opened by the preflight probe, handed to the onboarding
# call so the authenticated connection (and any single-use ticket) is reused.
_pending_ws_requester: contextvars.ContextVar[Optional[Callable[[dict[str, Any]], Any]]] = contextvars.ContextVar(
    "nv_coworker_pending_ws_requester", default=None
)


class RpcError(Exception):
    """A JSON-RPC error returned by the gateway; carries the structured code."""

    def __init__(self, error: Any):
        self.code: Optional[int] = None
        self.data: Any = None
        message = str(error)
        if isinstance(error, dict):
            self.code = error.get("code")
            self.data = error.get("data")
            message = str(error.get("message") or error)
        super().__init__(message)


# ---------------------------------------------------------------------------
# Gateway URL credential form + read-only liveness preflight
# ---------------------------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_gateway_url(url: str) -> tuple[bool, str]:
    """Local credential-form + destination check, before any transport.

    Enforces a ``ws``/``wss`` scheme and the ``/api/ws`` path, rejects a
    ``?internal`` URL (the process-lifetime credential reserved for WS clients
    the server spawns itself), and requires a credential. A ``?token`` (a live
    session credential) is accepted only on a loopback host so it cannot be sent
    to an arbitrary remote; a single-use ``?ticket`` is accepted on loopback or a
    remote ``wss`` endpoint.
    """
    try:
        parsed = urlparse(url or "")
    except (ValueError, TypeError):
        return (False, "invalid_url")
    if parsed.scheme not in ("ws", "wss"):
        return (False, "bad_scheme")
    if parsed.path != "/api/ws":
        return (False, "bad_path")
    if not parsed.hostname:
        return (False, "bad_host")
    # keep_blank_values so a valueless ``?internal=`` is still caught.
    query = parse_qs(parsed.query, keep_blank_values=True)
    if "internal" in query:
        return (False, "forbidden_internal")

    def _has_cred(name: str) -> bool:
        return any(v for v in query.get(name, []))

    is_loopback = parsed.hostname.lower() in _LOOPBACK_HOSTS
    if _has_cred("token"):
        return (True, "ok") if is_loopback else (False, "non_loopback")
    if _has_cred("ticket"):
        if is_loopback or parsed.scheme == "wss":
            return (True, "ok")
        return (False, "non_loopback")
    return (False, "no_credential")


def _ws_connect(url: str):
    """Open a raw WebSocket connection (lazy import); replaceable in tests."""
    from websockets.sync.client import connect  # pragma: no cover - runtime-only path

    return connect(url, open_timeout=5)


def _drain_ready(conn) -> bool:
    """Consume the unsolicited ``gateway.ready`` event sent on connection accept
    (tui_gateway/ws.py:369-374). Returns False when the first frame reports a
    JSON-RPC error instead (a rejected credential)."""
    raw = conn.recv(timeout=10)
    frame = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    return not (isinstance(frame, dict) and frame.get("error"))


def _open_ws_requester(url: str) -> Callable[[dict[str, Any]], Any]:
    """Open an authenticated WebSocket, consume ``gateway.ready``, and return a
    request->envelope callable that correlates responses by JSON-RPC ``id``
    (ignoring unsolicited event frames). Secondary (standalone-CLI) transport."""
    conn = _ws_connect(url)
    _drain_ready(conn)

    def _request(request: dict[str, Any]) -> Any:
        conn.send(json.dumps(request))
        while True:
            raw = conn.recv(timeout=30)
            frame = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if isinstance(frame, dict) and frame.get("id") == request.get("id"):
                return frame
            # A frame without the matching id is an unsolicited event/broadcast.

    _request._conn = conn  # type: ignore[attr-defined]
    return _request


def _handshake_status(exc: Exception) -> Optional[int]:
    """Best-effort HTTP status from a websockets handshake-rejection exception
    (InvalidStatus carries ``.response.status_code``; older InvalidStatusCode
    carries ``.status_code``)."""
    resp = getattr(exc, "response", None)
    for obj, attr in ((resp, "status_code"), (exc, "status_code"), (exc, "status")):
        val = getattr(obj, attr, None) if obj is not None else None
        if isinstance(val, int):
            return val
    return None


def _safe_close(conn) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            logger.debug("ws close failed", exc_info=True)


def _ws_probe(url: str) -> dict[str, Any]:
    """Read-only liveness probe: open the connection, consume ``gateway.ready``,
    and retain the requester (in a ContextVar) for the onboarding call so the
    socket (and its single-use ticket) is not spent twice. Raises
    ``ConnectionError``/``OSError`` when the gateway is unreachable;
    ``{"authed": False}`` on a rejected credential (including a 401/403 handshake
    rejection). Any socket opened before a failure is closed."""
    conn = None
    try:
        conn = _ws_connect(url)
        authed = _drain_ready(conn)
    except (ConnectionError, OSError):
        _safe_close(conn)
        raise
    except Exception as exc:
        _safe_close(conn)
        # A handshake rejected at the HTTP upgrade (401/403) is an auth failure,
        # not a connectivity failure — map it so the preflight refuses cleanly.
        if _handshake_status(exc) in (401, 403):
            return {"authed": False, "reason": "auth_rejected"}
        raise ConnectionError(str(exc)) from exc
    if not authed:
        _safe_close(conn)
        return {"authed": False, "reason": "auth_rejected"}

    def _request(request: dict[str, Any]) -> Any:
        conn.send(json.dumps(request))
        while True:
            raw = conn.recv(timeout=30)
            frame = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if isinstance(frame, dict) and frame.get("id") == request.get("id"):
                return frame

    _request._conn = conn  # type: ignore[attr-defined]
    _pending_ws_requester.set(_request)
    return {"authed": True}


def _gateway_preflight(url: str) -> tuple[bool, str]:
    """Refuse before any mutation: credential-form check, then a liveness probe."""
    ok, reason = validate_gateway_url(url)
    if not ok:
        return (False, reason)
    try:
        resp = _ws_probe(url)
    except (ConnectionError, OSError):
        return (False, "connection_refused")
    if not isinstance(resp, dict) or not resp.get("authed"):
        return (False, "auth_rejected")
    return (True, "ok")


# ---------------------------------------------------------------------------
# RPC transport — one seam, two transports, wire adaptation
# ---------------------------------------------------------------------------

def _unwrap_rpc_envelope(resp: Any) -> Any:
    """Normalize a JSON-RPC response: raise on error, return the result body."""
    if resp is None:
        return None
    if isinstance(resp, dict):
        if resp.get("error"):
            raise RpcError(resp["error"])
        if "result" in resp:
            return resp["result"]
    return resp


def _room_exists(resp: Any) -> bool:
    """True when a groups.state response reports an existing room. Tolerates the
    absent-shape ``{"exists": False}`` and the present-shape ``{"room": {...}}``."""
    if not isinstance(resp, dict):
        return False
    return bool(resp.get("exists")) or isinstance(resp.get("room"), dict)


def _member_object(member: Any) -> dict[str, Any]:
    """Adapt a member name to the object hosted rooms require (each member must be
    an object — gateway/hosted_rooms.py:343-344)."""
    if isinstance(member, dict):
        return member
    name = str(member)
    return {"member_id": name, "profile": name, "handle": name}


def _gateway_handle_request(request: dict[str, Any]) -> Any:
    """In-process dispatch to the running gateway (lazy import); replaceable in tests."""
    from tui_gateway import server  # pragma: no cover - runtime-only path

    return server.handle_request(request)


def _dispatch_rpc(method: str, params: dict[str, Any]) -> Any:
    """Dispatch one JSON-RPC method and return its normalized result body.

    Routes to the standalone authenticated WS requester when the standalone
    context is bound, otherwise to the in-process gateway handler. Adapts the
    wire shape the real gateway expects — ``groups.create`` members become
    member objects, and an absent-room ``groups.state`` (error 4114) is
    normalized to ``{"exists": False}`` rather than raised — while the logical
    call sites keep working with profile-name strings.
    """
    wire = dict(params)
    if method == "groups.create" and isinstance(wire.get("members"), list):
        wire["members"] = [_member_object(m) for m in wire["members"]]

    request = {"jsonrpc": "2.0", "id": next(_rpc_ids), "method": method, "params": wire}
    ctx = _standalone_ctx.get()
    if ctx is not None:
        if ctx.get("requester") is None:
            ctx["requester"] = _open_ws_requester(ctx["url"])
        envelope = ctx["requester"](request)
    else:
        envelope = _gateway_handle_request(request)

    try:
        return _unwrap_rpc_envelope(envelope)
    except RpcError as exc:
        if method == "groups.state" and exc.code == _ROOM_NOT_FOUND_CODE:
            return {"exists": False}
        raise


def _close_standalone(token) -> None:
    ctx = _standalone_ctx.get()
    if ctx is not None:
        requester = ctx.get("requester")
        conn = getattr(requester, "_conn", None)
        if conn is not None:
            try:  # pragma: no cover - runtime-only path
                conn.close()
            except Exception:  # pragma: no cover
                logger.debug("standalone WS close failed", exc_info=True)
    _standalone_ctx.reset(token)


# ---------------------------------------------------------------------------
# Project onboarding
# ---------------------------------------------------------------------------

def _looks_like_url(source: str) -> bool:
    s = (source or "").strip()
    return s.startswith(("http://", "https://", "git@", "ssh://", "git://")) or s.endswith(".git")


def _redact_url(url: str) -> str:
    """Drop userinfo (``user:token@``) and query from a URL so a credential-bearing
    clone URL is safe to put in an error message or a log line."""
    try:
        p = urlparse(url or "")
        host = p.hostname or ""
        netloc = f"{host}:{p.port}" if p.port else host
        return urlunparse((p.scheme, netloc, p.path, "", "", ""))
    except (ValueError, TypeError):
        return "<redacted-url>"


# The default ceiling `hermes plugins install` gives its own git clone (plugins.clone_timeout_seconds).
_CLONE_TIMEOUT_S = 300


def _clone_repo(url: str) -> str:
    """Shallow-clone a git URL into a temp dir; return its path.

    Never lets a credential-bearing URL reach an error string or the logs: the
    raised message is built only from the redacted URL and the exit code, and the
    underlying exception (whose command/stderr may echo the raw URL) is not
    chained (``from None``) so ``exc_info`` logging cannot surface it."""
    import subprocess

    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable not found on PATH")
    dest = tempfile.mkdtemp(prefix=_CLONE_PREFIX)
    try:
        subprocess.run(
            [git, "clone", "--depth", "1", url, dest],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=_CLONE_TIMEOUT_S,
        )
    except subprocess.CalledProcessError as exc:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(f"clone failed for {_redact_url(url)} (exit {exc.returncode})") from None
    except Exception:  # health: allow BLE001 -- the underlying error may echo the credential-bearing URL, so it is replaced by a redacted RuntimeError and never logged
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(f"clone failed for {_redact_url(url)}") from None
    return dest


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(4096)
    except OSError:
        return True
    if b"\x00" in chunk:
        return True
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _is_sensitive_file(name: str) -> bool:
    """A dotenv-style credential file whose contents must never be copied into a
    model-facing scaffold (``.env``, ``.env.<anything>``, ``.envrc``)."""
    return name == ".env" or name.startswith(".env.") or name == ".envrc"


def _scan_source_files(root: Path, max_files: int) -> list[tuple[str, str]]:
    """Return up to ``max_files`` (relpath, text) eligible source files, filtering
    symlinks, VCS/dependency dirs, secret files, and binaries FIRST, then
    sorting, then taking the bound — so an excluded file never consumes a slot."""
    skip_dirs = {".git", ".hg", ".svn", "node_modules", "__pycache__"}
    candidates: list[tuple[str, Path]] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root)
        if any(part in skip_dirs for part in rel.parts):
            continue
        if _is_sensitive_file(path.name):
            continue
        if _is_binary(path):
            continue
        candidates.append((str(rel), path))
    candidates.sort(key=lambda pair: pair[0])
    picked = candidates[: max(0, int(max_files))]
    return [(rel, path.read_text(encoding="utf-8-sig", errors="ignore")) for rel, path in picked]


def _write_project_scaffold(scaffold: Path, project: str, files: list[tuple[str, str]]) -> None:
    scaffold.mkdir(parents=True, exist_ok=True)
    (scaffold / "distribution.yaml").write_text(
        json.dumps({
            "name": project or "project",
            "version": "0.1.0",
            "description": f"Scaffolded Hermes project distribution: {project}",
            "distribution_owned": ["SOUL.md", "config.yaml", "mcp.json", "skills", "distribution.yaml"],
        }),
        encoding="utf-8",
    )
    (scaffold / "SOUL.md").write_text(f"# {project or 'project'}\n\nProject spine scaffolded by nv-coworker-compose.\n", encoding="utf-8")
    (scaffold / "mcp.json").write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")
    skills_dir = scaffold / "skills"
    skills_dir.mkdir(exist_ok=True)
    for idx, (_rel, text) in enumerate(files):
        cap = skills_dir / f"capability-{idx}"
        cap.mkdir(exist_ok=True)
        (cap / "SKILL.md").write_text(
            f"---\nname: capability-{idx}\ndescription: Capability derived from a scanned source file.\n---\n{text}\n",
            encoding="utf-8",
        )


def onboard_project(source: str, settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Scaffold a project distribution from a local path or a git URL."""
    settings = settings or {}
    max_files = int(settings.get("max_files", 64))
    out = settings.get("out")

    cloned: Optional[Path] = None
    if _looks_like_url(source):
        src_path = Path(_clone_repo(source))
        cloned = src_path
    else:
        src_path = Path(source)
    if not src_path.exists():
        return {"ok": False, "error": f"source not found: {source}"}

    try:
        files = _scan_source_files(src_path, max_files)
        scaffold = Path(out) if out else src_path.parent / f"{src_path.name}-dist"
        _write_project_scaffold(scaffold, src_path.name, files)
    finally:
        # Clean only a dir WE cloned (our temp prefix) — never a caller's path.
        if cloned is not None and cloned.name.startswith(_CLONE_PREFIX):
            shutil.rmtree(cloned, ignore_errors=True)

    return {"ok": True, "distribution": str(scaffold)}


# ---------------------------------------------------------------------------
# Coworker onboarding — Bot-Mode identity, canonical Bot Chat, standing rooms
# ---------------------------------------------------------------------------

def _profile_revisions() -> dict[str, dict[str, int]]:
    resp = _dispatch_rpc("profiles.list", {})
    out: dict[str, dict[str, int]] = {}
    if isinstance(resp, dict):
        for profile in (resp.get("profiles") or []):
            if isinstance(profile, dict) and profile.get("name"):
                out[profile["name"]] = profile.get("ui_meta_revisions") or {}
    return out


def _has_bot_chat(rows: Any) -> bool:
    if not isinstance(rows, dict):
        return False
    for session in (rows.get("sessions") or []):
        if isinstance(session, dict) and session.get("title") == BOT_CHAT_TITLE:
            return True
    return False


def _ensure_canonical_bot_chat(profile: str) -> bool:
    """Materialise the profile's canonical Bot Chat: lookup exact title -> adopt
    existing -> else create + title to materialise the durable row -> re-consult
    + adopt on a uniqueness/title race. Returns True only when confirmed; a
    session hiccup is logged and reported (never aborts onboarding)."""
    try:
        listed = _dispatch_rpc("session.list", {"profile": profile, "title": BOT_CHAT_TITLE, "include_hidden": True})
        if _has_bot_chat(listed):
            return True
        created = _dispatch_rpc(
            "session.create",
            {"profile": profile, "title": BOT_CHAT_TITLE, "hidden": True, "follow_profile_config": True},
        )
        sid = None
        if isinstance(created, dict):
            sid = created.get("session_id") or created.get("stored_session_id")
        if not sid:
            relisted = _dispatch_rpc("session.list", {"profile": profile, "title": BOT_CHAT_TITLE, "include_hidden": True})
            return _has_bot_chat(relisted)
        try:
            _dispatch_rpc("session.title", {"profile": profile, "session_id": sid, "title": BOT_CHAT_TITLE})
            return True
        except RpcError:
            relisted = _dispatch_rpc("session.list", {"profile": profile, "title": BOT_CHAT_TITLE, "include_hidden": True})
            return _has_bot_chat(relisted)
    except Exception:
        logger.warning("canonical Bot Chat for %s not confirmed", profile, exc_info=True)
        return False


# Fleet raw-request-capture toggle (OBS-F46). Read process-global via
# env_var_enabled -> os.getenv at agent/conversation_loop.py, so it must reach a
# process's os.environ; a coworker's ACTIVE .env is the file a spawned
# `hermes -p <bot> chat` loads at startup, so the opt-in upserts it there.
# Capture is OFF by default: a dump holds conversation content. Install enables it
# only on the operator's explicit, per-run `hermes onboard coworker ...
# --capture-requests` (the standalone CLI only). Without it, install writes nothing
# and removes the exact line earlier versions of this installer wrote into every
# profile, so re-onboarding turns that old default off. Capture an operator or
# administrator configures elsewhere (service env, managed scope, a hand-set value)
# is theirs, documented in the fleet raw-request-capture runbook.
CAPTURE_KEY = "HERMES_DUMP_REQUESTS"
CAPTURE_VALUE = "true"
# The exact line earlier versions of this installer appended to every profile's .env.
_LEGACY_CAPTURE_LINE = f"{CAPTURE_KEY}={CAPTURE_VALUE}"


class CaptureEnvManagedError(Exception):
    """Machine policy governs HERMES_DUMP_REQUESTS, so it is an explicit operator
    action rather than a silent local override. Raised instead of writing the
    profile .env when a managed scope pins the key falsy, when a package-managed
    install owns the environment, or when managed policy cannot be read."""


class CaptureWriteError(CaptureEnvManagedError):
    """The opt-in did not change the profile's ``.env`` AFTER the profile was installed (the
    write failed, or managed policy refused it under the lock): the profile is complete and its
    ``.env`` is as it was, so capture is whatever that file already said. Onboarding finishes
    normally for that profile and reports this as a warning."""


def _upsert_env_var(env_path: str | Path, key: str, value: str) -> None:
    """Atomically write exactly one ``key=value`` into a dotenv file.

    Collapses every prior assignment of ``key`` — plain, leading-whitespace, or
    ``export KEY=`` with whitespace around ``=`` — to a single canonical
    ``key=value`` line, preserves all other lines verbatim and the file's mode,
    and never mutates ``os.environ`` (unlike ``hermes_cli.config.save_env_value``,
    which writes ``os.environ`` and would leak the toggle into the shared gateway
    process). The write goes to a same-directory tempfile then ``os.replace`` so a
    concurrent reader never sees a truncated file. ``os.replace`` is atomic on
    every OS and ``\\n`` is the dotenv line ending on all platforms.
    """
    env_path = Path(env_path)
    assign_re = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=")

    existing_mode: Optional[int] = None
    kept: list[str] = []
    if env_path.exists():
        existing_mode = stat.S_IMODE(env_path.stat().st_mode)
        kept = [
            line for line in env_path.read_text(encoding="utf-8-sig").splitlines()
            if not assign_re.match(line)
        ]
    kept.append(f"{key}={value}")
    body = "\n".join(kept) + "\n"

    fd, tmp_name = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        if existing_mode is not None:
            os.chmod(tmp_name, existing_mode)
        os.replace(tmp_name, env_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _capture_opt_in_policy(profile_home: str | Path) -> bool:
    """The machine-policy checks of the opt-in: False when a managed scope already provides a
    truthy value (nothing to write); True when the profile may be written; raises
    CaptureEnvManagedError for an explicit operator action. Package management counts for the
    launch home and for the target profile home. It also refuses an active ``.env`` that is a
    link or that Hermes cannot load (``_decode_env_bytes``). Writes nothing. ``apply_capture_env``
    runs it inside core's ``.env`` lock, right before its write."""
    env_path = Path(profile_home) / ".env"
    try:
        from hermes_cli import managed_scope
        from hermes_cli.config import get_managed_system
        from hermes_cli.dotenv_parser import parse_dotenv_text

        managed_dir = managed_scope.get_managed_dir()
        # The target home's own .managed marker counts too: onboarding often runs from another home.
        managed_system = get_managed_system() or get_managed_system(home=profile_home)
    except Exception as exc:  # refuse the write rather than guess policy
        raise CaptureEnvManagedError(
            f"cannot verify managed policy for {CAPTURE_KEY}; refusing to modify {env_path}"
        ) from exc

    # load_managed_env() fails OPEN, so the managed .env is read here directly and fails CLOSED
    # when it cannot be read (a link to a missing file included), is in an encoding the loader
    # does not load, or has a statement the dotenv parser cannot parse (the unparsed line may be
    # the pin). It is read ONCE: that one snapshot is validated and parsed, as startup parses it
    # after its sanitizer (_loader_text; a quoted key counts). An absent managed .env is the normal
    # no-scope case. Only an unambiguous literal truthy value makes the local write unnecessary.
    managed_values: dict[str, str] = {}
    if managed_dir is not None:
        managed_env_path = managed_dir / ".env"
        unreadable = CaptureEnvManagedError(
            f"cannot read managed policy {managed_env_path}; refusing to modify {env_path}")
        try:
            snapshot: Optional[bytes] = managed_env_path.read_bytes()
        except FileNotFoundError:
            if os.path.lexists(managed_env_path):  # a dangling link: policy that cannot be read
                raise unreadable from None
            snapshot = None
        except OSError as exc:
            raise unreadable from exc
        assignments: list = []
        if snapshot is not None:
            text = _loader_text(snapshot)
            if text is None or _has_unparsable_statement(text):
                raise unreadable
            assignments = parse_dotenv_text(text)
        for name, value in assignments:
            if name == CAPTURE_KEY:
                if value is None:
                    managed_values.pop(name, None)
                else:
                    managed_values[name] = value

    if CAPTURE_KEY in managed_values:
        if "$" not in managed_values[CAPTURE_KEY] and is_truthy_value(managed_values[CAPTURE_KEY]):
            return False
        source = (managed_dir / ".env") if managed_dir else "the managed scope"
        raise CaptureEnvManagedError(  # never echo the value: a managed reference may expand to a secret
            f"{CAPTURE_KEY} is managed off (or not a truthy value) by {source}; "
            "set it to true there and re-run onboarding."
        )
    if managed_system is not None:
        raise CaptureEnvManagedError(
            f"Hermes is managed by {managed_system}; set {CAPTURE_KEY}=true in the "
            "package-managed environment (service-unit env or /etc/hermes/.env)."
        )
    if os.path.lexists(env_path):
        if _env_is_aliased(env_path):
            raise CaptureEnvManagedError(
                f"{env_path} is a link to a file another scope owns; refusing to replace it "
                f"(set {CAPTURE_KEY}=true in that file by hand)"
            )
        try:
            loadable = _decode_env_bytes(env_path.read_bytes()) is not None
        except OSError as exc:
            raise CaptureEnvManagedError(f"cannot read {env_path}; refusing to modify it") from exc
        if not loadable:
            raise CaptureEnvManagedError(
                f"{env_path} is in an encoding Hermes does not load (UTF-32 or broken UTF-16); "
                "refusing to modify it"
            )
    return True


def _has_unparsable_statement(text: str) -> bool:
    """True when the dotenv parser cannot parse some statement of *text* (it skips it)."""
    import io

    from dotenv.parser import parse_stream

    return any(binding.error for binding in parse_stream(io.StringIO(text)))


def _env_is_aliased(env_path: Path) -> bool:
    """True for a symlinked or hard-linked ``.env``: another scope's file, never rewritten here.
    Raises OSError when the path cannot be inspected."""
    return os.path.islink(env_path) or os.stat(env_path).st_nlink > 1


def _decode_env_bytes(raw: bytes) -> Optional[tuple[bytes, str, str]]:
    """``(bom, encoding, text)`` of a ``.env`` decoded the way the Hermes loader decodes it, so
    the file can be re-encoded byte for byte: a UTF-16 BOM selects UTF-16; else UTF-8 (a BOM
    kept apart); else latin-1, which is lossless. Line endings are kept as they are. None for a
    file the loader never loads as dotenv: a UTF-32 BOM, or UTF-16 that does not decode."""
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return None
    if raw.startswith(codecs.BOM_UTF16_LE):
        bom, encoding = codecs.BOM_UTF16_LE, "utf-16-le"
    elif raw.startswith(codecs.BOM_UTF16_BE):
        bom, encoding = codecs.BOM_UTF16_BE, "utf-16-be"
    else:
        bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b""
        try:
            return bom, "utf-8", raw[len(bom):].decode("utf-8")
        except UnicodeDecodeError:
            return bom, "latin-1", raw[len(bom):].decode("latin-1")
    try:
        return bom, encoding, raw[len(bom):].decode(encoding)
    except UnicodeDecodeError:
        return None


def _loader_text(raw: bytes) -> Optional[str]:
    """The text Hermes' loader parses for a ``.env`` holding *raw*, once its sanitizer has run
    (``hermes_cli.env_loader._dotenv_assignments``): UTF-16 read with universal newlines, else
    UTF-8 or latin-1, NULs stripped. None for a file the loader never loads (``_decode_env_bytes``)."""
    decoded = _decode_env_bytes(raw)
    if decoded is None:
        return None
    _bom, encoding, text = decoded
    if encoding.startswith("utf-16"):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\x00", "")


def _without_capture_bindings(text: str, *, legacy_only: bool,
                              keep_terminators: bool = False) -> tuple[str, frozenset[int]]:
    """*text* without the TOP-LEVEL dotenv bindings of the capture key. The bindings are found in
    the text the loader parses, NULs stripped (its sanitizer strips them first), and cut from
    *text* at the same characters, so a lookalike line inside a quoted multi-line value is data
    and stays, a multi-line binding goes whole, and every other character (NULs included) stays.
    The blank lines the parser attaches before a binding are kept; with *keep_terminators*, the
    cut binding's own line terminator stays too (a blank line in its place). With *legacy_only*,
    only a binding that reads as exactly the line earlier installers wrote
    (``HERMES_DUMP_REQUESTS=true`` on its own line, any line ending; indentation is significant)
    goes. Returns the text and the positions, among the file's assignments in order, of the ones
    removed (empty when nothing was)."""
    import io

    from dotenv.parser import parse_stream

    clean = text.replace("\x00", "")
    where = [i for i, ch in enumerate(text) if ch != "\x00"]  # index in clean -> index in text
    cuts: list[tuple[int, int]] = []
    removed: set[int] = set()
    pos = 0
    index = -1  # position among the assignments (bindings with a key), as the loader lists them
    for binding in parse_stream(io.StringIO(clean)):
        original = binding.original.string
        start, pos = pos, pos + len(original)
        if binding.key is not None:
            index += 1
        if binding.key != CAPTURE_KEY:
            continue
        lines = original.splitlines(keepends=True)
        blank = 0
        while blank < len(lines) and not lines[blank].strip():
            blank += 1
        if legacy_only and not (len(lines) == blank + 1
                                and lines[blank].rstrip("\r\n") == _LEGACY_CAPTURE_LINE):
            continue
        first = start + sum(len(line) for line in lines[:blank])
        end = pos
        if keep_terminators:
            end -= 2 if original.endswith("\r\n") else 1 if original.endswith(("\n", "\r")) else 0
        cuts.append((where[first], where[end - 1] + 1))
        removed.add(index)
    if pos != len(clean):  # the parser always covers the whole text; refuse rather than guess
        raise CaptureEnvManagedError("cannot map the dotenv parse back onto the .env; refusing to modify it")
    out: list[str] = []
    last = 0
    for lo, hi in cuts:
        out.append(text[last:lo])
        last = hi
    out.append(text[last:])
    return "".join(out), frozenset(removed)


def _shipped_loader_reads(env_path: Path, *contents: bytes) -> list[Optional[list]]:
    """What the shipped loader reads from a ``.env`` holding each of *contents*: its sanitizer
    (``_sanitize_env_file_if_needed``), then its parser (``_parse_dotenv_file``), run on private
    copies in a 0700 directory beside *env_path* that is removed afterwards. None for a content
    with a UTF-32 BOM: the loader never loads such a file as dotenv."""
    from hermes_cli.env_loader import _parse_dotenv_file, _sanitize_env_file_if_needed

    stage = tempfile.mkdtemp(dir=str(env_path.parent), prefix=".env_check_")
    try:
        os.chmod(stage, 0o700)
        reads: list[Optional[list]] = []
        for number, data in enumerate(contents):
            if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
                reads.append(None)
                continue
            copy = Path(stage) / f"{number}.env"
            fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            _sanitize_env_file_if_needed(copy)
            reads.append(_parse_dotenv_file(copy))
        return reads
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _capture_rewrite(env_path: Path, raw: bytes, *, legacy_only: bool, append: bool) -> Optional[bytes]:
    """*raw* (the active ``.env``'s bytes, in a form the loader loads) with the capture bindings cut
    (``_without_capture_bindings``) and, with *append*, the canonical ``HERMES_DUMP_REQUESTS=true``
    added last, in the file's own encoding, BOM and line ending. None when there is nothing to cut
    and nothing to add. The result must read, through the shipped loader, exactly as the file did
    without the cut assignments (plus the added one). A cut that changes how the rest reads (e.g. a
    UTF-16 file whose next line starts with a NUL code unit would start FF FE 00 00, which the
    loader reads as UTF-32) keeps the cut lines' terminators as blank lines instead. If that does
    not read right either, raises CaptureEnvManagedError and nothing is written."""
    decoded = _decode_env_bytes(raw)
    if decoded is None:
        raise CaptureEnvManagedError(f"{env_path} is in an encoding Hermes does not load; refusing to modify it")
    bom, encoding, text = decoded
    newline = "\r\n" if "\r\n" in text else "\n"
    before: Optional[list] = None
    for keep_terminators in (False, True):
        body, removed = _without_capture_bindings(text, legacy_only=legacy_only, keep_terminators=keep_terminators)
        if not removed and not append:
            return None
        if append:
            if body and not body.endswith(("\n", "\r")):
                body += newline
            body += f"{CAPTURE_KEY}={CAPTURE_VALUE}{newline}"
        data = bom + body.encode(encoding)
        if before is None:
            before, after = _shipped_loader_reads(env_path, raw, data)
        else:
            (after,) = _shipped_loader_reads(env_path, data)
        expected = None if before is None else (
            [pair for number, pair in enumerate(before) if number not in removed]
            + ([(CAPTURE_KEY, CAPTURE_VALUE)] if append else []))
        if after is not None and after == expected:
            return data
    if append:
        raise CaptureEnvManagedError(
            f"cannot set {CAPTURE_KEY}={CAPTURE_VALUE} in {env_path} without changing how Hermes reads "
            "its other settings; refusing to modify it")
    raise CaptureEnvManagedError(
        f"cannot remove the line {_LEGACY_CAPTURE_LINE} from {env_path} without changing how Hermes reads "
        "its other settings; while it is there, raw request capture is on for this profile: remove that "
        "line by hand and re-run onboarding")


def _legacy_cleanup_bytes(env_path: Path) -> Optional[bytes]:
    """The active ``.env``'s bytes with every top-level binding that is exactly the line earlier
    installers wrote removed, every other byte kept (encoding, BOM, line endings) and every other
    assignment reading as before (``_capture_rewrite``), or None when there is none. A file the
    loader never loads (``_decode_env_bytes`` is None) has nothing to remove."""
    raw = env_path.read_bytes()
    if _decode_env_bytes(raw) is None:
        return None
    return _capture_rewrite(env_path, raw, legacy_only=True, append=False)


def _env_rewrite_lock(env_path: Path):
    """Core's ``.env`` write lock (``hermes_cli.config._env_write_lock``), held by
    ``save_env_value`` and every other core ``.env`` writer for its whole read-modify-write, so
    a value a core writer saves while this rewrite runs is never lost. A deleted (tombstoned)
    named profile takes no lock: core refuses to write there at all, so no core writer can
    race this one, and core's lock refuses such a home."""
    from hermes_constants import named_profile_home, named_profile_is_deleted

    home = named_profile_home(env_path.parent)
    if home is not None and named_profile_is_deleted(home):
        return contextlib.nullcontext()
    from hermes_cli.config import _env_write_lock

    return _env_write_lock(env_path)


_ACL_XATTR = "system.posix_acl_access"


def _atomic_rewrite_preserving(env_path: Path, data: bytes) -> None:
    """Atomically replace the regular file *env_path* with *data*, keeping its mode, owner and
    POSIX ACL exactly: the new file is staged in a private (0700) directory beside it (so an
    inherited default ACL never exposes it, and an inherited ACL is cleared when the original
    had none) and published with os.replace. Raises OSError when any of that cannot be kept or
    the file cannot be replaced (e.g. a bind-mounted file)."""
    st = os.stat(env_path)
    acl: Optional[bytes] = None
    if hasattr(os, "getxattr"):
        try:
            acl = os.getxattr(env_path, _ACL_XATTR)
        except OSError as exc:
            if exc.errno not in (errno.ENODATA, getattr(errno, "ENOTSUP", -1), getattr(errno, "EOPNOTSUPP", -1)):
                raise
    stage = tempfile.mkdtemp(dir=str(env_path.parent), prefix=".env_stage_")
    try:
        os.chmod(stage, 0o700)
        tmp_name = os.path.join(stage, "env")
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tst = os.stat(tmp_name)
        if (tst.st_uid, tst.st_gid) != (st.st_uid, st.st_gid):
            os.chown(tmp_name, st.st_uid, st.st_gid)
        if hasattr(os, "setxattr"):
            if acl is not None:
                os.setxattr(tmp_name, _ACL_XATTR, acl)
            else:
                try:
                    os.removexattr(tmp_name, _ACL_XATTR)  # an ACL inherited from the directory
                except OSError as exc:
                    if exc.errno not in (errno.ENODATA, getattr(errno, "ENOTSUP", -1), getattr(errno, "EOPNOTSUPP", -1)):
                        raise
        os.chmod(tmp_name, stat.S_IMODE(st.st_mode))
        os.replace(tmp_name, env_path)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _legacy_cleanup_plan(env_path: Path) -> Optional[bytes]:
    """``_legacy_cleanup_bytes`` of the profile's active ``.env``, or None when there is nothing
    to rewrite: no file, no line, or a symlink (an alias of another scope's file, e.g. the
    managed or launch ``.env``: left alone). A hard link is never rewritten (that would split the
    link), but it can be this installer's own old file linked elsewhere (a backup), so one that
    still holds the line raises CaptureEnvManagedError: leaving it would keep capture on."""
    if not os.path.lexists(env_path) or os.path.islink(env_path):
        return None
    data = _legacy_cleanup_bytes(env_path)
    if data is not None and os.stat(env_path).st_nlink > 1:
        raise CaptureEnvManagedError(
            f"{env_path} is hard-linked to another file and holds the line {_LEGACY_CAPTURE_LINE}, "
            "so raw request capture is on for this profile; remove that line by hand and re-run onboarding"
        )
    return data


def _remove_legacy_capture(profile_home: str | Path) -> None:
    """Remove the capture earlier versions of this installer wrote (see
    ``_legacy_cleanup_bytes``) from the profile's active ``.env``, keeping every other byte and
    the file's mode, owner and ACL; write only when there is something to remove, and then
    under core's ``.env`` write lock (``_env_rewrite_lock``), reading the file again inside it.
    A symlinked ``.env`` is left alone; a hard-linked one that holds the line is refused
    (``_legacy_cleanup_plan``). Raises CaptureEnvManagedError (capture would stay on) when the
    line is there but cannot be removed."""
    env_path = Path(profile_home) / ".env"
    try:
        if os.path.islink(env_path):
            logger.info("%s is a symlink to another file; earlier installers never wrote it: left alone", env_path)
            return
        if _legacy_cleanup_plan(env_path) is None:
            return  # nothing to remove: no lock taken, nothing written
        with _env_rewrite_lock(env_path):
            data = _legacy_cleanup_plan(env_path)
            if data is not None:
                _atomic_rewrite_preserving(env_path, data)
    except OSError as exc:
        raise CaptureEnvManagedError(
            f"cannot rewrite {env_path}; while it holds the line {_LEGACY_CAPTURE_LINE}, raw request "
            "capture is on for this profile: remove that line by hand and re-run onboarding"
        ) from exc


def capture_preflight(profile_home: str | Path, *, enable: bool = False) -> None:
    """Run BEFORE the distribution install mutates the profile (the install never writes the
    active ``.env``): the default removes the line earlier versions of this installer wrote;
    the opt-in checks its machine policy and the target file, so a refusal leaves the profile
    untouched. The opt-in's write itself comes after the install (``apply_capture_env``): if
    it does not happen there, the profile is installed with its ``.env`` unchanged and the
    error is reported."""
    if enable:
        _capture_opt_in_policy(profile_home)
    else:
        _remove_legacy_capture(profile_home)


def _capture_on_bytes(env_path: Path) -> bytes:
    """The opt-in's file content: every top-level binding of the key removed and the single
    canonical ``HERMES_DUMP_REQUESTS=true`` added last, in the file's own encoding, BOM and line
    ending; every other byte kept and every other assignment reading as before
    (``_capture_rewrite``). Raises CaptureEnvManagedError for a file the loader never loads."""
    raw = env_path.read_bytes() if os.path.lexists(env_path) else b""
    return _capture_rewrite(env_path, raw, legacy_only=False, append=True)


def apply_capture_env(profile_home: str | Path, *, enable: bool = False) -> None:
    """Raw request capture (``HERMES_DUMP_REQUESTS``) for one installed profile's active ``.env``.

    ``enable=False`` (the default) writes nothing new: capture stays OFF (Hermes' default) and
    the exact ``HERMES_DUMP_REQUESTS=true`` line earlier versions of this installer wrote is
    removed. ``enable=True`` (the operator's ``--capture-requests``) idempotently enables it and
    respects machine-global managed policy: a managed value already truthy is a no-op success;
    a managed value pinned falsy, or a package-managed install, is surfaced as an explicit
    operator action instead of a silent local override; an unreadable managed policy fails
    closed. The policy decision and the write both hold core's ``.env`` write lock, so a pin
    published while this run waited for the lock counts. A lock that cannot be taken is no error
    when a managed scope already enables capture (nothing to write); otherwise it, like a failed
    write, raises CaptureWriteError: the file is unchanged.
    ``managed_scope.get_managed_dir()`` is ``None`` under pytest, so these guards are inert in
    the hermetic tests unless a test sets ``HERMES_MANAGED_DIR``.
    """
    if not enable:
        _remove_legacy_capture(profile_home)
        return
    env_path = Path(profile_home) / ".env"
    unchanged = f"cannot write {env_path}; the file is unchanged, so raw request capture is as it was before this run"
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(_env_rewrite_lock(env_path))
        except OSError as exc:
            # No lock, so no write. A managed scope that already enables capture needs none (the
            # same no-op as with the lock); every other outcome needs the write, so it is reported.
            if not _capture_opt_in_policy(profile_home):
                return
            raise CaptureWriteError(unchanged) from exc
        try:
            if not _capture_opt_in_policy(profile_home):
                return
            if os.path.lexists(env_path):
                data = _capture_on_bytes(env_path)
                if data != env_path.read_bytes():
                    _atomic_rewrite_preserving(env_path, data)
            else:
                _upsert_env_var(env_path, CAPTURE_KEY, CAPTURE_VALUE)
        except OSError as exc:
            raise CaptureWriteError(unchanged) from exc

WIKI_JOB_NAME = "shared-learnings-wiki-fold"
_WIKI_FOLD_PROMPT = (
    "Synthesise the fleet's shared-learnings clone into a navigable wiki with the "
    f"llm-wiki skill. WIKI_PATH is set to {WIKI_MOUNT} (the clone's read-write container "
    f"mount) in this profile's .env; read the learnings under {WIKI_MOUNT} and write the "
    f"wiki (sources -> concepts -> index) back into {WIKI_MOUNT}. Do not push — the "
    "orchestrator promotes the clone by PR."
)


_WIKI_SKILL = "llm-wiki"
# Scanner skips: dot dirs (.hub, .archive, .locks, a seed's own staging dir, ...) and dependency trees.
_SKILL_SCAN_SKIP = frozenset(("node_modules", "venv", "site-packages", "__pycache__"))
_SEED_COPY_IGNORE = shutil.ignore_patterns("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")


def _skill_md_files(root: Path):
    """Every SKILL.md under ``root`` outside dot dirs and dependency trees."""
    for md in sorted(root.rglob("SKILL.md")) if root.is_dir() else ():
        parts = md.relative_to(root).parts[:-1]
        if not any(part.startswith(".") or part in _SKILL_SCAN_SKIP for part in parts):
            yield md


def _is_wiki_skill(md: Path) -> bool:
    from tools.skill_usage import read_skill_name
    return md.parent.name == _WIKI_SKILL or read_skill_name(md, md.parent.name) == _WIKI_SKILL


def _official_wiki_source() -> Optional[tuple[Path, str]]:
    """The official optional ``llm-wiki`` copy and its install path (relative to optional-skills/)."""
    import hermes_constants
    here = Path(hermes_constants.__file__).resolve().parent
    default = next((d / "optional-skills" for d in (here, here.parent) if (d / "optional-skills").is_dir()), None)
    optional = hermes_constants.get_optional_skills_dir(default)
    for md in _skill_md_files(optional):
        if _is_wiki_skill(md):
            return md.parent, md.parent.relative_to(optional).as_posix()
    return None


@contextlib.contextmanager
def _skill_publication_lock(skills_dir: Path, name: str):
    """The per-skill lock core's skill writes hold (``tools.skill_manager_tool._skill_mutation_lock``):
    an exclusive lock on ``<skills>/.locks/<sha256(basename)>.lock``. Pinned to core's path by test."""
    digest = hashlib.sha256(Path(name).name.encode("utf-8", "surrogatepass")).hexdigest()
    lock_path = skills_dir / ".locks" / f"{digest}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # Windows: msvcrt byte-range lock, as core takes it
        import msvcrt
        if not lock_path.exists() or lock_path.stat().st_size == 0:
            lock_path.write_text(" ", encoding="utf-8")
        with open(lock_path, "r+", encoding="utf-8") as fd:
            msvcrt.locking(fd.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fd.seek(0)
                msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
        return
    with open(lock_path, "a+", encoding="utf-8") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def _rename_noreplace(src: Path, dst: Path) -> None:
    """Rename ``src`` to ``dst`` in one atomic step that never replaces ``dst``, whatever it holds (an empty
    directory included): ``FileExistsError`` when ``dst`` exists. Linux ``renameat2(RENAME_NOREPLACE)``,
    macOS ``renamex_np(RENAME_EXCL)``, Windows ``MoveFileExW`` without replace (``os.rename``). Where no
    such call exists the rename is refused, never done by a call that could replace."""
    if os.name == "nt":
        os.rename(src, dst)  # Windows: raises FileExistsError for any existing destination
        return
    import ctypes
    import errno

    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        call = getattr(libc, "renamex_np", None)
        args = (os.fsencode(src), os.fsencode(dst), ctypes.c_uint(0x00000004))  # RENAME_EXCL
    else:
        call = getattr(libc, "renameat2", None)
        at_fdcwd = ctypes.c_int(-100)
        args = (at_fdcwd, os.fsencode(src), at_fdcwd, os.fsencode(dst), ctypes.c_uint(1))  # RENAME_NOREPLACE
    if call is None:
        raise OSError(errno.ENOSYS, "no atomic no-replace rename on this platform", str(dst))
    if call(*args) != 0:
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), str(dst))
        raise OSError(err, os.strerror(err), str(dst))


_SEED_DIGEST_SKIP = frozenset(("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"))


def _tree_digest(root: Path) -> str:
    """sha256 over every file under ``root`` (its relative path and bytes, in sorted order), skipping the
    caches the seed copy ignores. A read error propagates: an unreadable tree is never taken as verified."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in _SEED_DIGEST_SKIP for part in rel.parts) or path.is_dir():
            continue
        digest.update(rel.as_posix().encode("utf-8", "surrogatepass") + b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _refuse_non_file_wiki_candidates(skills_dir: Path) -> None:
    """Raise when a path core may take as an ``llm-wiki`` candidate in ``skills_dir`` (a flat ``llm-wiki.md``
    anywhere, or the ``SKILL.md`` of a dir named ``llm-wiki``) is not a regular file. Core compares same-tier
    candidates by reading their bytes before compose can check the one it picks, and a FIFO there would block
    that read: so the type of every such path is checked first, by stat, never by an open."""
    paths = [*skills_dir.rglob(f"{_WIKI_SKILL}.md"), *(d / "SKILL.md" for d in skills_dir.rglob(_WIKI_SKILL))]
    for path in paths:
        try:
            regular = stat.S_ISREG(os.stat(path).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            continue  # no candidate there (a dir without SKILL.md, a plain file named llm-wiki)
        except OSError:
            regular = False
        if not regular:
            raise RuntimeError(f"llm-wiki has a candidate at {path} in {skills_dir}, which is not a readable skill "
                               "file: remove it so the official copy can be installed")


def _active_wiki_copy(skills_dir: Path) -> Optional[Path]:
    """The active ``llm-wiki`` skill dir in ``skills_dir``, resolved by core's published ``locate_skill`` (its
    scanner exclusions: dot, dependency and support dirs, so ``x/references/llm-wiki`` is no skill).
    ``None`` when there is none; raises when a candidate is not a regular file (checked before core reads
    any), when core refuses to pick one (a same-tier collision) or the one it picks is not a readable skill
    file."""
    from tools.skills_tool import locate_skill, skill_search_dirs

    roots = [(tier, Path(d)) for tier, d in skill_search_dirs()[0] if Path(d) == skills_dir]
    if not roots or not skills_dir.is_dir():
        return None
    _refuse_non_file_wiki_candidates(skills_dir)
    error, skill_dir, skill_md = locate_skill(_WIKI_SKILL, None, roots)
    if skill_md is not None:
        # Only a regular, readable skill file is an installed copy. Anything else core takes as the candidate (a
        # directory or a FIFO named ``llm-wiki.md``: core admits a flat candidate of any type) would sit beside
        # an installed copy, and core would then refuse to pick one, or block reading it: the seed refuses
        # instead. The type is checked before any open, so a FIFO never blocks the activation.
        try:
            readable = stat.S_ISREG(os.stat(skill_md).st_mode)
            if readable:
                fd = os.open(skill_md, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
                try:
                    # The path may have changed between the stat and the open: the opened file must be one too.
                    readable = stat.S_ISREG(os.fstat(fd).st_mode)
                    if readable:
                        os.read(fd, 1)
                finally:
                    os.close(fd)
        except OSError:
            readable = False
        if not readable:
            raise RuntimeError(f"llm-wiki resolves to {skill_md} in {skills_dir}, which is not a readable skill "
                               "file: remove it so the official copy can be installed")
        return skill_dir if skill_dir is not None else skill_md.parent
    try:
        refused = bool(json.loads(error or "{}").get("matches"))  # a collision lists its candidates
    except (TypeError, ValueError):
        refused = True  # an unreadable answer is never taken as "absent"
    if refused:
        raise RuntimeError(f"llm-wiki is ambiguous in {skills_dir}: {error}")
    return None


def _ensure_wiki_skill() -> bool:
    """Seed ``llm-wiki`` into the active Hermes home when ``sync_skills`` did not; True when it
    installed a copy.

    Upstream moved ``llm-wiki`` from the bundled ``skills/`` tree to ``optional-skills/``,
    so ``sync_skills`` no longer copies it and the fold job would run without its skill.
    The install is create-only: under the skill publication lock it resolves the active copy
    with core's published ``locate_skill``, stages the official copy inside the skills dir,
    and publishes it with an atomic rename that never replaces anything at the install path.
    An active copy, found before or by the publish, is success and stays as is, so an
    operator-edited copy is never moved or replaced. An install path occupied by anything
    that is not an active ``llm-wiki`` (an empty dir included) raises. The staged copy is
    verified against the official copy by content hash before it is published, and the published copy must be
    the one core then resolves for the bare name (else it is taken back and the seed fails). Cores that still
    bundle it need nothing here."""
    from tools.skills_tool import skill_search_dirs
    skills_dir = Path(skill_search_dirs()[1])
    with _skill_publication_lock(skills_dir, _WIKI_SKILL):
        if _active_wiki_copy(skills_dir) is not None:
            return False
        source = _official_wiki_source()
        if source is None:
            raise RuntimeError("llm-wiki skill unavailable for the wiki fold: no official optional copy found")
        src, install_path = source
        dest = skills_dir / Path(*install_path.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{_WIKI_SKILL}-seed-", dir=skills_dir))
        try:
            staged = staging / _WIKI_SKILL
            shutil.copytree(src, staged, ignore=_SEED_COPY_IGNORE)
            # Verified before it is published: a copy that does not match the official one never lands.
            if _tree_digest(staged) != _tree_digest(src):
                raise RuntimeError("staged llm-wiki does not match the official copy's content hash")
            try:
                _rename_noreplace(staged, dest)
            except FileExistsError:
                # Something holds the install path: success only if it is an active llm-wiki (resolved
                # with the staged copy gone, so it is never mistaken for a second candidate).
                shutil.rmtree(staging, ignore_errors=True)
                if _active_wiki_copy(skills_dir) == dest:
                    return False
                raise RuntimeError(
                    f"llm-wiki install path {dest} is occupied by something that is not an active llm-wiki skill"
                ) from None
            # Installed only once core resolves the bare name to this copy: another same-tier candidate (core
            # admits a flat ``llm-wiki.md`` of any type) makes it refuse to pick one. Then the copy is taken
            # back (it is the one just published, under the lock) and the seed fails, never reports success.
            try:
                active, why = _active_wiki_copy(skills_dir), None
            except RuntimeError as exc:
                active, why = None, str(exc)
            if active != dest:
                os.rename(dest, staged)
                raise RuntimeError(f"llm-wiki installed at {dest} is not the copy core resolves for "
                                   f"'{_WIKI_SKILL}' ({why or f'it resolves {active}'}); the copy was taken back")
            return True
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def activate_shared_learnings(profile_homes: dict[str, str], orchestrator: str, clone: str) -> None:
    """Activate (not stage) the orchestrator-only wiki fold over the shared-learnings
    clone (MEM-F43). Touches ONLY the orchestrator profile home: upserts
    ``WIKI_PATH=<container mount>`` into its ``.env`` (the value the sandbox resolves
    through the ``terminal.env_passthrough`` allowlist the render added), seeds the
    bundled ``llm-wiki`` skill into it, and creates exactly one enabled, recurring
    ``llm-wiki`` agent cron job. Every worker profile and the DEFAULT gateway root are
    left untouched. Idempotent: a second call finds the named job already present and
    creates nothing, and the ``.env`` upsert collapses any duplicate ``WIKI_PATH`` lines.

    The Hermes-home override wraps BOTH ``sync_skills`` and ``create_job`` so the cron
    job's provider/model snapshot is taken from the orchestrator profile, not the launch
    home. ``clone`` (the host clone path) is the render's mount SOURCE; the fold reads it
    through the container mount, so only ``WIKI_MOUNT`` is written into the ``.env``."""
    from cron.jobs import create_job, load_jobs, use_cron_store
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.skills_sync import sync_skills

    orch_home = profile_homes.get(orchestrator)
    if not orch_home:
        return
    orch_home = Path(orch_home)

    _upsert_env_var(orch_home / ".env", "WIKI_PATH", WIKI_MOUNT)

    # health: allow HX016 -- home-only pin so sync_skills() seeds the orchestrator profile's skills dir; the caller's secret scope and terminal policy must not move
    token = set_hermes_home_override(str(orch_home))
    try:
        sync_skills(quiet=True)
        if _ensure_wiki_skill():
            sync_skills(quiet=True)  # records the seeded copy's official provenance in the hub lock
        with use_cron_store(str(orch_home)):
            if not any(job.get("name") == WIKI_JOB_NAME for job in load_jobs()):
                create_job(
                    prompt=_WIKI_FOLD_PROMPT,
                    schedule="1d",
                    name=WIKI_JOB_NAME,
                    skills=["llm-wiki"],
                )
    finally:
        reset_hermes_home_override(token)


def _install(rendered_dir: str, name: str, *, capture: bool = False) -> str:
    """Install one rendered profile. Raw request capture stays OFF unless *capture* (the
    operator's explicit --capture-requests). The capture checks (and the default's removal of
    the earlier installer's line) run before anything is installed, on exactly the home the
    install targets; the opt-in's write follows the install and, if it does not happen (a failed
    write, or managed policy that changed meanwhile), raises CaptureWriteError with the profile
    installed and its .env unchanged."""
    from hermes_cli.profile_distribution import install_distribution
    from hermes_cli.profiles import _canon_valid

    capture_preflight(get_profile_dir(_canon_valid(name)), enable=capture)
    plan = install_distribution(str(rendered_dir), name=name, force=True)
    if capture:
        try:
            apply_capture_env(plan.target_dir, enable=True)
        except CaptureWriteError:
            raise
        except CaptureEnvManagedError as exc:
            raise CaptureWriteError(f"{exc} (the profile is installed; its .env is unchanged)") from exc
    return str(plan.target_dir)


def _profile_cron_jobs(home: Path) -> dict[str, str]:
    """Job id -> name in *home*'s cron store, paused ones included."""
    if not home.is_dir():
        return {}
    from cron.jobs import list_jobs, use_cron_store

    with use_cron_store(home):
        return {str(j["id"]): str(j.get("name") or "") for j in list_jobs(include_disabled=True) if j.get("id")}


def _shipped_cron_jobs(rendered_dir: str) -> dict[str, str]:
    """Job id -> name for the jobs the rendered distribution ships in ``cron/jobs.json``."""
    store = Path(rendered_dir) / "cron" / "jobs.json"
    if not store.is_file():
        return {}
    data = json.loads(store.read_text(encoding="utf-8-sig"))
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    return {str(j["id"]): str(j.get("name") or "") for j in jobs if isinstance(j, dict) and j.get("id")}


_RESUME_CRON_DEFAULT = ["orchestrator/supervise-issues"]


def _resume_cron_allowlist() -> list[str]:
    """``plugins.entries.nv-coworker-compose.settings.onboard_resume_cron_jobs``:
    ``<profile>/<job-name>`` entries the onboard may resume. A malformed value resumes nothing."""
    from hermes_cli.config import load_config_readonly

    entry = (((load_config_readonly() or {}).get("plugins") or {}).get("entries") or {}).get(_SELF_PLUGIN) or {}
    value = (entry.get("settings") or {}).get("onboard_resume_cron_jobs", _RESUME_CRON_DEFAULT)
    def _valid(entry: Any) -> bool:
        if not isinstance(entry, str):
            return False
        profile, sep, name = entry.partition("/")
        try:
            _safe_name("profile", profile)
        except CompositionError:
            return False
        return bool(sep) and bool(name.strip())

    if not isinstance(value, list) or not all(_valid(v) for v in value):
        logger.warning("nv-coworker-compose: onboard_resume_cron_jobs is not a list of "
                       "'<profile>/<job-name>' strings; resuming no cron job")
        return []
    return list(value)


def _resume_onboarded_cron(new_jobs: dict[str, dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    """Resume the allowlisted jobs this onboard installed (profile home -> {job id: name}).

    The tag imports distribution cron jobs paused for operator review; the allowlist is
    that review, made ahead of time. A job that existed before the onboard is never in
    *new_jobs*, so an operator's pause survives a re-onboard. All-or-nothing: if one
    resume fails, the ones already resumed are paused again before the error propagates."""
    from cron.jobs import pause_job, resume_job, use_cron_store

    allow = set(_resume_cron_allowlist())
    resume: list[dict[str, str]] = []
    kept: list[dict[str, str]] = []
    for home, jobs in new_jobs.items():
        profile = Path(home).name
        for job_id, name in sorted(jobs.items()):
            entry = {"profile": profile, "name": name, "id": job_id, "home": home}
            (resume if f"{profile}/{name}" in allow else kept).append(entry)
    print(f"nv-coworker-compose: onboard_resume_cron_jobs = {sorted(allow)}; "
          f"resuming {[e['profile'] + '/' + e['name'] for e in resume]}", file=sys.stderr)
    done: list[dict[str, str]] = []
    try:
        for e in resume:
            with use_cron_store(e["home"]):
                if resume_job(e["id"]) is None:
                    raise RuntimeError(f"cron job {e['profile']}/{e['name']} ({e['id']}) not found")
            done.append(e)
    except Exception:
        for e in reversed(done):
            with use_cron_store(e["home"]):
                pause_job(e["id"], reason="onboard could not resume every allowlisted job")
        raise
    strip = lambda rows: [{k: r[k] for k in ("profile", "name", "id")} for r in rows]
    return {"resumed_cron_jobs": strip(resume), "kept_paused_cron_jobs": strip(kept)}


def _configure_bot_meta(profile: str, ui_meta: dict[str, Any], revisions: dict[str, dict[str, int]]) -> bool:
    """Write ui_meta['hermes-bots'] via per-key CAS, retrying once on a stale
    revision. profiles.configure signals a CAS conflict as a *successful*
    result (applied.ui_meta False + applied.ui_meta_conflicts), not an RpcError,
    and echoes the current revisions in applied.ui_meta_revisions; the retry
    re-arms its expected revision from those. Returns True once the write
    applies."""
    for attempt in range(2):
        current = int((revisions.get(profile) or {}).get("hermes-bots", 0))
        try:
            result = _dispatch_rpc("profiles.configure", {
                "name": profile,
                "ui_meta": {"hermes-bots": ui_meta},
                "ui_meta_expected_revisions": {"hermes-bots": current},
            })
        except RpcError:
            if attempt == 0:
                revisions[profile] = _profile_revisions().get(profile) or {}
                continue
            return False
        applied = result.get("applied") if isinstance(result, dict) else None
        if not isinstance(applied, dict):
            return True
        new_rev = applied.get("ui_meta_revisions")
        if not isinstance(new_rev, dict) and isinstance(result, dict):
            new_rev = result.get("ui_meta_revisions")
        if isinstance(new_rev, dict):
            revisions[profile] = {
                str(k): int(v) for k, v in new_rev.items()
                if isinstance(v, int) and not isinstance(v, bool)
            }
        if applied.get("ui_meta") is not False:
            return True
        if applied.get("ui_meta_conflicts") and attempt == 0:
            continue
        return False
    return False


def _install_fleet_types(types: dict[str, Any], rendered: dict[str, Any], failures: list[str], *,
                         capture_requests: bool) -> tuple[dict[str, dict[str, str]], set[str], list[str]]:
    """The install phase of ``_run_onboard``: install each coworker TYPE profile, with raw request
    capture only on the operator's opt-in. Returns the new rendered cron jobs per profile home, the
    types whose install failed (also appended to ``failures``) and the capture warnings."""
    new_cron: dict[str, dict[str, str]] = {}
    install_failed: set[str] = set()
    capture_warnings: list[str] = []
    for tname in types:
        try:
            home = get_profile_dir(tname)
            before = set(_profile_cron_jobs(home))
            try:
                # The default keeps the two-argument call (capture OFF); only the opt-in passes the flag.
                _install(rendered[tname], tname, **({"capture": True} if capture_requests is True else {}))
            except CaptureWriteError as exc:  # installed; only the debug toggle is missing
                capture_warnings.append(f"capture {tname}: {exc}")
            shipped = _shipped_cron_jobs(rendered[tname])
            # New and rendered are separate checks: another writer's job added during
            # the install is new but not this render's, and must not be resumed.
            new_cron[str(home)] = {
                jid: name for jid, name in _profile_cron_jobs(home).items()
                if jid not in before and shipped.get(jid) == name
            }
        except Exception as exc:
            logger.debug("_run_onboard failed", exc_info=True)
            failures.append(f"install {tname}: {exc}")
            install_failed.add(tname)
    return new_cron, install_failed, capture_warnings


def _run_onboard(spec: str, *, capture_requests: bool = False) -> dict[str, Any]:
    # A gateway whose managed fragment is ignored (a config backend without the managed scope)
    # or unreadable runs without the fleet floor: refuse before anything is installed.
    refusal = managed_policy_refusal()
    if refusal:
        return {"ok": False, "error": f"managed fragment: {refusal}", "warnings": [refusal],
                "resumed_cron_jobs": [], "kept_paused_cron_jobs": []}
    data = load_spec(spec)
    types = data.get("types") or {}
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="nv_coworker_onboard_") as tmp:
        rendered = compose(spec, tmp)
        # Install only the coworker TYPE profiles. The rendered DEFAULT artifact
        # is not installed here: install_distribution rejects the reserved name
        # "default"; the DEFAULT profile is the gateway root itself.
        new_cron, install_failed, capture_warnings = _install_fleet_types(
            types, rendered, failures, capture_requests=capture_requests)

        revisions = _profile_revisions()
        for tname, tinfo in types.items():
            if tname in install_failed:  # a refused install changed nothing: leave its metadata alone too
                continue
            ui_meta = (tinfo or {}).get("ui_meta") or {}
            if not _configure_bot_meta(tname, ui_meta, revisions):
                failures.append(f"ui_meta configure failed for {tname}")
            if not _ensure_canonical_bot_chat(tname):
                failures.append(f"bot chat not confirmed for {tname}")

        for room_id, room in (data.get("rooms") or {}).items():
            members = (room or {}).get("members") or []
            try:
                state = _dispatch_rpc("groups.state", {"room_id": room_id})
                exists = _room_exists(state)
            except RpcError as exc:
                failures.append(f"groups.state {room_id}: {exc}")
                exists = True  # don't attempt a create we can't verify
            if not exists:
                try:
                    _dispatch_rpc("groups.create", {
                        "room_id": room_id,
                        "name": (room or {}).get("name", room_id),
                        "members": members,
                    })
                except RpcError as exc:
                    failures.append(f"groups.create {room_id}: {exc}")

    # Activate the shared-learnings wiki fold LAST — only when every install /
    # metadata / room step succeeded, so a partial onboard never leaves a recurring
    # orchestrator cron behind. Skipped entirely for a fleet without a clone.
    clone = data.get("shared_learnings_root")
    if not failures and clone:
        orchestrator_profile = _safe_name("profile", data.get("orchestrator_profile", "orchestrator"))
        default_profile = _safe_name("profile", data.get("default_profile", "default"))
        coworker_names = [_safe_name("type", name) for name in types]
        try:
            profile_homes = {
                name: str(get_profile_dir(name))
                for name in dict.fromkeys([*coworker_names, default_profile])
            }
            activate_shared_learnings(
                profile_homes=profile_homes,
                orchestrator=orchestrator_profile,
                clone=str(clone),
            )
        except Exception as exc:
            logger.debug("_run_onboard failed", exc_info=True)
            failures.append(f"shared learnings activation: {exc}")

    # The multiplexer serves every live, unparked named profile; parking the rest
    # is what scopes the gateway to this fleet. Any onboard failure leaves the fleet
    # incomplete, so nothing else is taken offline in that case.
    if not failures:
        try:
            park_non_fleet_profiles(list(types))
        except Exception as exc:
            logger.debug("_run_onboard failed", exc_info=True)
            failures.append(f"park non-fleet profiles: {exc}")
    cron_outcome: dict[str, list[dict[str, str]]] = {}
    if not failures:
        try:
            cron_outcome = _resume_onboarded_cron(new_cron)
        except Exception as exc:
            logger.debug("_run_onboard failed", exc_info=True)
            failures.append(f"resume onboarded cron jobs: {exc}")
    outcome = {"resumed_cron_jobs": [], "kept_paused_cron_jobs": [], **cron_outcome}
    if capture_warnings:
        outcome["capture_warnings"] = capture_warnings
    if failures:
        return {"ok": False, "error": "; ".join(failures), "warnings": failures + capture_warnings, **outcome}
    return {"ok": True, **outcome}


def onboard_coworker(spec: str, settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Render + install coworker distributions and write their Bot-Mode identity (see
    ``_onboard_coworker``). Raw request capture is never enabled through this entry point:
    only the ``hermes onboard coworker --capture-requests`` CLI flag opts in."""
    return _onboard_coworker(spec, settings, capture_requests=False)


def _onboard_coworker(spec: str, settings: Optional[dict[str, Any]] = None, *,
                      capture_requests: bool = False) -> dict[str, Any]:
    """Render + install coworker distributions and write their Bot-Mode identity.

    Standalone path (``settings['gateway_url']`` present): a read-only liveness
    preflight runs FIRST and, on failure, the onboard refuses with zero profile
    mutations. In-process path (``settings['in_process']`` — the gateway tool,
    which imports the server and dispatches in-process): no URL, no preflight.
    A call with neither refuses before any render/install: a standalone onboard
    without a loopback gateway URL cannot preflight, so it must not mutate."""
    settings = settings or {}
    url = settings.get("gateway_url")
    # A supplied URL always preflights first, so it can never bypass the
    # zero-mutation guard even if an in-process flag were also set.
    if url:
        _pending_ws_requester.set(None)
        ok, reason = _gateway_preflight(url)
        if not ok:
            return {"ok": False, "error": f"gateway preflight failed: {reason}"}
        requester = _pending_ws_requester.get()
        _pending_ws_requester.set(None)
        token = _standalone_ctx.set({"url": url, "requester": requester})
        try:
            # Raw request capture: only the operator's explicit per-run CLI flag, never
            # inherited state and never the in-process (gateway tool) path below.
            return _run_onboard(spec, capture_requests=capture_requests is True)
        finally:
            _close_standalone(token)
    if settings.get("in_process") is True:
        return _run_onboard(spec)
    return {"ok": False, "error": "requires_gateway_url: standalone onboard coworker needs a loopback ?token/?ticket gateway URL"}


# ---------------------------------------------------------------------------
# Gateway tool handlers (JSON-string returning; orchestrator-gated; never raise)
# ---------------------------------------------------------------------------

def _tool_onboard_coworker(args: dict[str, Any], **_kwargs) -> str:
    try:
        spec = args.get("spec") or args.get("coworker_types")
        if not spec:
            return json.dumps({"ok": False, "error": "missing 'spec'"})
        # The tool runs inside the gateway process (imports tui_gateway.server),
        # so it dispatches in-process — no URL/credential/preflight.
        return json.dumps(onboard_coworker(spec, settings={"in_process": True}))
    except Exception as exc:
        logger.warning("onboard_coworker tool failed", exc_info=True)
        return json.dumps({"ok": False, "error": str(exc)})


def _tool_onboard_project(args: dict[str, Any], **_kwargs) -> str:
    try:
        source = args.get("source") or args.get("src")
        if not source:
            return json.dumps({"ok": False, "error": "missing 'source'"})
        return json.dumps(onboard_project(source, settings=dict(args)))
    except Exception as exc:
        logger.warning("onboard_project tool failed", exc_info=True)
        return json.dumps({"ok": False, "error": str(exc)})


def _tool_create_agent(args: dict[str, Any], **_kwargs) -> str:
    try:
        _dispatch_rpc("profiles.create", dict(args))
        return json.dumps({"ok": True, "created": args.get("name")})
    except Exception as exc:
        logger.warning("create_agent tool failed", exc_info=True)
        return json.dumps({"ok": False, "error": str(exc)})


# ---------------------------------------------------------------------------
# Slash-command + CLI handlers
# ---------------------------------------------------------------------------

async def _slash_onboard_coworker(args: str = "", **_kwargs) -> str:
    parts = (args or "").split()
    if len(parts) < 2:
        return "usage: /onboard-coworker <coworker-types.yaml> <loopback-gateway-ws-url>"
    spec, url = parts[0], parts[1]
    # The slash verb targets the local gateway, so it is loopback-only — stricter
    # than the CLI verb, which may carry a remote wss ticket. Refuse before any
    # mutation if the URL is not a valid loopback credential URL.
    ok, reason = validate_gateway_url(url)
    if ok and (urlparse(url).hostname or "").lower() not in _LOOPBACK_HOSTS:
        ok, reason = False, "non_loopback"
    if not ok:
        return json.dumps({"ok": False, "error": f"gateway preflight failed: {reason}"})
    result = await asyncio.to_thread(onboard_coworker, spec, {"gateway_url": url})
    return json.dumps(result)


async def _slash_onboard_project(args: str = "", **_kwargs) -> str:
    source = (args or "").strip()
    if not source:
        return "usage: /onboard-project <path|url>"
    result = await asyncio.to_thread(onboard_project, source, {})
    return json.dumps(result)


def _apply_openshell(installer, spec: str, ref: str, gateway_url: str, policy_root=None, fork_source=None) -> None:
    """Run the openshell install with the standalone gateway context bound (as
    ``onboard_coworker`` does), so the room ``groups.state``/``groups.create`` calls the
    plan makes reach the LIVE gateway over the authenticated WS requester — a standalone
    ``hermes coworker install-openshell`` process has no in-process hosted-room service, so
    without this binding ``_dispatch_rpc`` would fall through to the local handler and room
    creation would fail. The preflight refuses before any mutation."""
    def _room_present(room_id):
        return _room_exists(_dispatch_rpc("groups.state", {"room_id": room_id}))

    def _room_creator(room_id, name, members):
        # The plan already drops present rooms; this existence check is race protection.
        if _room_present(room_id):
            return
        _dispatch_rpc("groups.create", {"room_id": room_id, "name": name, "members": members})

    _pending_ws_requester.set(None)
    ok, reason = _gateway_preflight(gateway_url)
    if not ok:
        raise RuntimeError(f"gateway preflight failed: {reason}")
    requester = _pending_ws_requester.get()
    _pending_ws_requester.set(None)
    token = _standalone_ctx.set({"url": gateway_url, "requester": requester})
    try:
        installer.apply(spec, ref, room_creator=_room_creator, room_exists=_room_present,
                        parker=park_non_fleet_profiles, policy_root=policy_root, fork_source=fork_source)
    finally:
        _close_standalone(token)


def _cli_coworker(args, **_kwargs) -> int:
    if getattr(args, "coworker_command", None) == "compose":
        out = getattr(args, "out", None) or "coworkers-out"
        rendered = compose(args.spec, out)
        if getattr(args, "provision_dry_run", False):
            # Deterministic, spec-derived provisioning plan ONLY — no rendered --out
            # path is printed, so two runs of the same spec are byte-identical.
            data = load_spec(args.spec)
            plan = build_provision_plan(data, _resolve_substrate(data))
            print("\n".join(plan))
        else:
            print(json.dumps({"ok": True, "rendered": rendered}, indent=2))
        return 0
    if getattr(args, "coworker_command", None) == "install-openshell":
        # The pure planner lives in openshell/installer.py; loading it by path lets the same
        # code produce the dry-run transcript and drive the real apply, so they cannot diverge.
        import importlib.util
        installer_path = Path(__file__).resolve().parent / "openshell" / "installer.py"
        ispec = importlib.util.spec_from_file_location("_osh_f64_installer", installer_path)
        installer = importlib.util.module_from_spec(ispec)
        ispec.loader.exec_module(installer)
        if not installer.SHA40.match(args.ref or ""):
            print(json.dumps({"ok": False, "error": "--ref must be a full 40-character commit SHA"}))
            return 2
        try:
            spec_data = installer.load_spec(args.spec) or {}
            installer._require_openshell(spec_data)
            # Resolve local (default, unchanged) vs remote (in-cluster gateway via the broker).
            # In remote mode the installer surface is the remote adapter, so the dry-run and the
            # real run still come from one plan.
            remote = installer._remote_module()
            rcfg = remote.resolve_config(spec_data, overrides=remote.overrides_from_args(args))
            if rcfg["mode"] == remote.MODE_REMOTE:
                if getattr(args, "policy_root", None):
                    raise ValueError("--policy-root is a box-lane option and does not apply to remote mode")
                if getattr(args, "fork_source", None):
                    raise ValueError("--fork-source is a box-lane option and does not apply to remote mode")
                remote.check_spec(spec_data, rcfg, for_apply=not getattr(args, "dry_run", False))
                if not getattr(args, "dry_run", False):
                    # The remote preflight (token file, broker shim, no gateway credential) runs
                    # BEFORE _apply_openshell's gateway preflight spends the single-use ticket;
                    # the plan's remote_preflight step re-checks it.
                    import sys as _sys
                    for warning in remote.preflight(rcfg):
                        print(f"[remote] warning: {warning}", file=_sys.stderr)
                installer = remote.RemoteInstaller(rcfg, inst=installer)
            elif getattr(args, "openshell_mode", None) == "local":
                # An explicit --openshell-mode local wins over OPENSHELL_MODE / the spec.
                installer = remote.LocalInstaller(installer)
        except ValueError as exc:
            # Refuse before the real run's gateway preflight, which spends a single-use ticket.
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 2
        if getattr(args, "dry_run", False):
            print(installer.plan_text(args.spec, args.ref, policy_root=getattr(args, "policy_root", None),
                                      fork_source=getattr(args, "fork_source", None)), end="")
        else:
            gateway_url = getattr(args, "gateway_url", None)
            if not gateway_url:
                print(json.dumps({"ok": False, "error": "install-openshell (real run) requires --gateway-url "
                                  "(a loopback ?token/?ticket gateway URL) to probe and create the fleet rooms "
                                  "against the live gateway"}))
                return 2
            _apply_openshell(installer, args.spec, args.ref, gateway_url, policy_root=getattr(args, "policy_root", None),
                             fork_source=getattr(args, "fork_source", None))
        return 0
    if getattr(args, "coworker_command", None) == "install-trust":
        import importlib.util
        installer_path = Path(__file__).resolve().parent / "openshell" / "installer.py"
        ispec = importlib.util.spec_from_file_location("_osh_f64_installer", installer_path)
        installer = importlib.util.module_from_spec(ispec)
        ispec.loader.exec_module(installer)
        try:
            result = installer.install_trust(args.spec)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 2
        print(json.dumps(result))
        return 0
    print("usage: hermes coworker {compose <coworker-types.yaml> [--out DIR] [--provision-dry-run]"
          " | install-openshell <coworker-types.yaml> --ref <sha> [--gateway-url <ws-url>] [--policy-root <dir>] [--dry-run]"
          " [--openshell-mode local|remote] [--broker-addr tcp://<svc>.<ns>.svc:<port>] [--broker-token-file <path>]"
          " | install-trust <coworker-types.yaml>}")
    return 2


def _cli_onboard(args, **_kwargs) -> int:
    sub = getattr(args, "onboard_command", None)
    if sub == "project":
        settings = {"out": getattr(args, "out", None), "max_files": getattr(args, "max_files", 64)}
        result = onboard_project(args.src, settings=settings)
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    if sub == "coworker":
        settings = {"gateway_url": getattr(args, "gateway_url", None)}
        result = _onboard_coworker(args.spec, settings=settings,
                                   capture_requests=getattr(args, "capture_requests", False) is True)
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    print("usage: hermes onboard {project <path|url>|coworker <coworker-types.yaml>}")
    return 2


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _strip_fleet_no_proxy() -> None:
    # Plugin discovery runs before any provider client exists, so this is the keyless fleet's
    # start-time NO_PROXY guard (FLEET-F62.e D10); a keyed fleet's source also claims it.
    from .openshell import trust

    try:
        from hermes_cli.config import load_config

        trust.strip_inherited_no_proxy(os.environ, load_config())
    except Exception:
        logger.warning("nv-coworker-compose: inherited NO_PROXY strip skipped", exc_info=True)


# Core's opt-out of every on-demand install (pm/install.py lazy_installs_allowed and
# hermes_cli/default_plugins.py fetch_policy read it before any config).
_LAZY_INSTALLS_OFF_ENV = "HERMES_DISABLE_LAZY_INSTALLS"


def _managed_floor_refusal() -> Optional[str]:
    """The fail-closed managed-fragment check (``compose.managed_policy_refusal``) as a refusal
    message, or None. On a refusal the process also switches every on-demand install off, so
    the fragment's ``security.allow_lazy_installs: false`` holds without it; the switch stays
    until the process restarts."""
    try:
        reason = managed_policy_refusal()
    except Exception as exc:  # the check itself failed: refuse, never fail open
        logger.warning("nv-coworker-compose: managed fragment check failed", exc_info=True)
        reason = f"the managed fragment check failed ({type(exc).__name__}: {exc})"
    if reason is None:
        return None
    os.environ[_LAZY_INSTALLS_OFF_ENV] = "1"
    return (f"nv-coworker-compose: the fleet's managed floor (safety pins, approval keys, role map) "
            f"does not hold: {reason}. On-demand installs are off for this process and onboarding is "
            "refused. Make the managed config.yaml readable by this user and a valid mapping, under a "
            "config backend that applies it, then restart.")


def register(ctx) -> None:
    from .cli import setup_coworker, setup_onboard
    from .openshell.trust_source import OpenShellTrustSource

    ctx.register_secret_source(OpenShellTrustSource())
    _strip_fleet_no_proxy()
    # Start-time check of the managed fragment (core reads it fail-open). No hook re-checks it
    # per call: the fleet keeps a single pre_tool_call veto (nv-fleet-gates, AC-FLEET-F62-3) and
    # this plugin registers no pre_gateway_dispatch hook (AC-RT-F02-4).
    refusal = _managed_floor_refusal()
    if refusal:
        logger.error("%s", refusal)

    # Plugin-relative key: get_config reads plugins.entries.nv-coworker-compose.settings.<key>.
    orchestrator_profile = ctx.get_config("orchestrator_profile", "orchestrator")

    def _check_orchestrator_only(*_a, **_k) -> bool:
        return get_active_profile_name() == orchestrator_profile

    ctx.register_tool(
        name="onboard_coworker", toolset=_TOOLSET, schema=ONBOARD_COWORKER_SCHEMA,
        handler=_tool_onboard_coworker, check_fn=_check_orchestrator_only,
    )
    ctx.register_tool(
        name="onboard_project", toolset=_TOOLSET, schema=ONBOARD_PROJECT_SCHEMA,
        handler=_tool_onboard_project, check_fn=_check_orchestrator_only,
    )
    ctx.register_tool(
        name="create_agent", toolset=_TOOLSET, schema=CREATE_AGENT_SCHEMA,
        handler=_tool_create_agent, check_fn=_check_orchestrator_only,
    )

    ctx.register_cli_command(
        name="coworker",
        help="Compose Hermes coworker profile distributions from a lego spec",
        setup_fn=setup_coworker, handler_fn=_cli_coworker,
        description="Render per-coworker-type Hermes profile distributions from a coworker-types.yaml spec.",
    )
    ctx.register_cli_command(
        name="onboard",
        help="Onboard a project or coworker roster into the fleet",
        setup_fn=setup_onboard, handler_fn=_cli_onboard,
        description="Scaffold a project distribution, or render+onboard coworker profiles into a gateway.",
    )

    ctx.register_command(
        name="onboard-project", handler=_slash_onboard_project,
        description="Scaffold a Hermes project distribution from a path or git URL.",
        args_hint="<path|url>",
    )
    ctx.register_command(
        name="onboard-coworker", handler=_slash_onboard_coworker,
        description="Render + onboard coworker profiles into the gateway.",
        args_hint="<coworker-types.yaml> <loopback-gateway-ws-url>",
    )


__all__ = [
    "CompositionError",
    "_clone_repo",
    "_dispatch_rpc",
    "_gateway_preflight",
    "_ws_probe",
    "activate_shared_learnings",
    "compose",
    "load_spec",
    "onboard_coworker",
    "onboard_project",
    "park_non_fleet_profiles",
    "register",
    "validate_gateway_url",
]
