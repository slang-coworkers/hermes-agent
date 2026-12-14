"""Product-hook registry of nv-fleet-gates (API_VERSION 1).

A downstream product plugin plugs product-specific behaviour into the generic gate at a small, closed set of points.
The registry is empty here, and every point then takes its empty-registry default, which is this plugin's own
behaviour.

A product plugin declares ``requires_plugins: [nv-fleet-gates]`` and, inside its own ``register(ctx)`` once
``ctx.has_plugin("nv-fleet-gates")`` is true, does::

    import nv_fleet_gates_product_hooks as hooks
    if hooks.API_VERSION == 1:
        hooks.register_product_hook(ctx, "early_veto", fn)

Directory plugins import under a per-scope package name, so this module publishes itself under the stable name
``nv_fleet_gates_product_hooks``. The first copy imported in a process owns the registry; every later copy (another
profile's scope, a reload) delegates to it.

Rules:
- the key is (Hermes home, point), with the home resolved inside the call; one owner (``ctx.plugin_id``) per key;
- a ctx without an owner (``plugin_id`` absent, not a string, or blank) gets ``ValueError`` and nothing is stored;
- the same owner registering again replaces its callable; another owner gets ``ValueError`` and nothing is stored;
- an unknown point is ``ValueError``, a non-callable ``TypeError``;
- absence is never cached, so a late registration applies from the next call;
- the unload callback is bound (``ctx.on_unload``, once per ctx and home) before the callable is stored: when
  binding raises or is interrupted, nothing is stored and a waiting registration is woken; another registration
  of the same ctx waits until the bind is done; a ctx that unloaded (in any home), or whose load timed out (it
  ignores ``on_unload``), gets ``RuntimeError`` before anything else and nothing is stored, now or later;
- unload removes the registrations that ctx made for its home and still holds: after a reload, the old ctx's
  unload leaves the points the new ctx registered in place, and an old ctx's registration that finishes after
  the new ctx's gets ``RuntimeError`` instead of replacing it (a failed bind keeps the ctx's place in that order);
- ``unregister_product_hooks(ctx)`` removes every registration of the owner for the current home.

A callable is called with keyword arguments only, the point's fields plus ``home``, and must accept ``**kwargs``
(fields may be added). One that raises or returns outside the point's contract is logged once per
(home, point, owner), and the point's on-error behaviour applies: the three vetoes block, ``own_post_threads``
raises so the gate blocks, ``session_taint`` answers tainted (a learnings write is refused), the others fall back to
their default path.
"""

from __future__ import annotations

import argparse
import itertools
import logging
import os
import sys
import threading
import weakref
from pathlib import Path
from typing import Any, Callable

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

API_VERSION = 1
PUBLISHED_NAME = "nv_fleet_gates_product_hooks"
VETO_POINTS = frozenset({"early_veto", "policy_veto", "delivery_veto"})
POINTS = VETO_POINTS | frozenset({"tool_result_rewrite", "room_session_kind", "own_post_threads", "forge_cli_parser",
                                   "session_taint"})
ROOM_KINDS = frozenset({"room", "unknown", "no"})

class _Binding:
    """One bind attempt: one ctx's unload callback for one home. The entries that ctx stores point at it; unload
    drops exactly those. Each attempt is its own object, so a callback left behind by a failed attempt retires
    nothing that a later attempt stored (it still bars the ctx when no bound attempt of it remains, see _unload).

    state: "pending" while ``ctx.on_unload`` runs, "bound" once it returned, "dead" after unload or a failed bind.
    seq orders the bindings by when their ctx first tried to register in the home (a retry after a failed bind
    keeps it): a newer one is a later load.
    """

    __slots__ = ("ctx", "seq", "state", "thread")

    def __init__(self, ctx: Any, seq: int):
        self.ctx = ctx  # held until dead, so id(ctx) in the _bound key stays unique
        self.state = "pending"
        self.seq = seq
        self.thread = threading.get_ident()


_lock = threading.RLock()
_changed = threading.Condition(_lock)  # a binding left "pending"
_seq = itertools.count(1)
# (home, point) -> (owner, callable, the _Binding of the ctx that stored it)
_hooks: dict[tuple[str, str], tuple[str, Callable[..., Any], _Binding]] = {}
# (home, id(ctx)) -> that ctx's pending or bound _Binding
_bound: dict[tuple[str, int], _Binding] = {}
# (home, id(ctx)) -> (a reference to the ctx, the seq of its first attempt in that home)
_first: dict[tuple[str, int], tuple[Callable[[], Any], int]] = {}
# id(ctx) -> a reference to a ctx whose unload ran (in any home) or whose load was abandoned: it never registers
_unloaded: dict[int, Callable[[], Any]] = {}
_profiles: dict[str, tuple[str, bool, object]] = {}  # home -> (profile, is_orchestrator, the publishing call's token)
_logged: set[tuple[str, str, str]] = set()


class ProductHookError(RuntimeError):
    """A failing ``own_post_threads`` hook; the gate turns it into a block."""


def _home_key(home: str | os.PathLike) -> str:
    return str(Path(os.fspath(home)).resolve())


def _current_home() -> str:
    return str(get_hermes_home().resolve())


def _owner(ctx) -> str:
    owner = getattr(ctx, "plugin_id", None)
    return owner if isinstance(owner, str) and owner.strip() else ""


def _refuse_other_owner(home: str, point: str, owner: str) -> None:
    held = _hooks.get((home, point))
    if held is not None and held[0] != owner:
        raise ValueError(
            f"nv-fleet-gates product-hook point {point!r} is already held by {held[0]!r} for this profile; "
            f"{owner!r} cannot register it too")


def _ref(ctx: Any) -> Callable[[], Any]:
    try:
        return weakref.ref(ctx)
    except TypeError:  # not weak-referenceable: keep it
        return lambda held=ctx: held


def _prune() -> None:
    for stale in [k for k, ref in _unloaded.items() if ref() is None]:
        del _unloaded[stale]
    for stale in [k for k, (ref, _) in _first.items() if ref() is None]:
        del _first[stale]


def _is_unloaded(ctx: Any) -> bool:
    ref = _unloaded.get(id(ctx))
    if ref is None:
        return False
    if ref() is ctx:
        return True
    del _unloaded[id(ctx)]  # that ctx is gone and the id belongs to another object now
    return False


def _remember_unloaded(ctx: Any) -> None:
    _prune()
    _unloaded[id(ctx)] = _ref(ctx)
    for gone in [k for k, (ref, _) in _first.items() if ref() is ctx]:
        del _first[gone]  # it never registers again, so its place in the order is not needed


def _first_seq(key: tuple[str, int], ctx: Any) -> int:
    """The seq of ctx's first attempt in this home: a retry after a failed bind keeps it, so it stays older."""
    held = _first.get(key)
    if held is not None and held[0]() is ctx:
        return held[1]
    _prune()
    seq = next(_seq)
    _first[key] = (_ref(ctx), seq)
    return seq


def _refuse_if_gone(key: tuple[str, int], ctx: Any, refused: str) -> None:
    """A ctx that unloaded in any home, or whose load timed out, registers nothing (checked under the lock)."""
    if getattr(ctx, "_load_abandoned", False) is True:
        # A host ctx whose load timed out ignores on_unload: nothing would ever unload what it stores.
        binding = _bound.get(key)
        if binding is not None:
            _end(key, binding, unloaded=True)
        else:
            _remember_unloaded(ctx)
    if _is_unloaded(ctx):
        raise RuntimeError(refused)


def register_product_hook(ctx, point: str, fn: Callable[..., Any]) -> None:
    if point not in POINTS:
        raise ValueError(f"unknown nv-fleet-gates product-hook point {point!r}; known: {sorted(POINTS)}")
    if not callable(fn):
        raise TypeError(f"nv-fleet-gates product hook for {point!r} must be callable")
    owner = _owner(ctx)
    if not owner:
        raise ValueError(f"nv-fleet-gates product hook for {point!r} needs an owner: the ctx has no plugin_id")
    home = _current_home()
    key = (home, id(ctx))
    refused = f"nv-fleet-gates product hook for {point!r}: the ctx was unloaded (or its load was abandoned)"
    attempt: _Binding | None = None  # the binding this call created, until it is bound or retired
    try:
        with _changed:
            while True:
                _refuse_if_gone(key, ctx, refused)
                _refuse_other_owner(home, point, owner)
                binding = _bound.get(key)
                if binding is None:
                    attempt = binding = _Binding(ctx, _first_seq(key, ctx))
                    _bound[key] = attempt
                    break
                if binding.state == "bound":
                    break
                if binding.thread == threading.get_ident():
                    raise RuntimeError(f"nv-fleet-gates product hook for {point!r}: registered from inside the "
                                       "ctx's own on_unload binding")
                _changed.wait()  # another thread is binding this ctx: publish only once it is bound
        if attempt is not None:
            # Bound before anything is stored, and outside the lock (the host runs unload callbacks under its own
            # locks). A ctx that cannot take the callback leaves no registration behind and may try again.
            ctx_ref = _ref(ctx)
            ctx.on_unload(lambda: _unload(key, attempt, ctx_ref))
            with _changed:
                if attempt.state == "pending":
                    attempt.state = "bound"
                _changed.notify_all()  # waiters wake now, not only in the finally an interrupt may skip
        with _changed:
            _refuse_if_gone(key, ctx, refused)  # it may have unloaded, here or in another home, meanwhile
            if binding.state != "bound" or _bound.get(key) is not binding:
                raise RuntimeError(refused)
            _refuse_other_owner(home, point, owner)  # another owner may have taken the point meanwhile
            held = _hooks.get((home, point))
            if held is not None and held[2] is not binding and held[2].seq > binding.seq:
                raise RuntimeError(f"nv-fleet-gates product hook for {point!r}: a later load of {owner!r} holds it")
            _hooks[(home, point)] = (owner, fn, binding)
    finally:
        if attempt is not None:
            # However this call ends (an error, an interrupt), its attempt is not left pending and waiters wake.
            with _changed:
                if attempt.state == "pending":
                    _end(key, attempt, unloaded=False)
                _changed.notify_all()


def unregister_product_hooks(ctx) -> int:
    owner = _owner(ctx)
    if not owner:
        return 0
    home = _current_home()
    with _lock:
        keys = [k for k, entry in _hooks.items() if k[0] == home and entry[0] == owner]
        for k in keys:
            del _hooks[k]
    return len(keys)


def _end(key: tuple[str, int], binding: _Binding, *, unloaded: bool) -> int:
    """Retire a binding: drop the entries it holds; ``unloaded`` also bars its ctx from registering again."""
    with _changed:
        if unloaded and binding.ctx is not None:
            _remember_unloaded(binding.ctx)
        binding.state = "dead"
        binding.ctx = None
        keys = [k for k, entry in _hooks.items() if entry[2] is binding]
        for k in keys:
            del _hooks[k]
        if _bound.get(key) is binding:
            del _bound[key]
        _changed.notify_all()
    return len(keys)


def _unload(key: tuple[str, int], binding: _Binding, ctx_ref: Callable[[], Any] | None = None) -> int:
    """The unload callback of one bind attempt: drops only the entries that attempt stored and still holds.

    The host runs it when it unloads the ctx. An attempt already retired (a failed or interrupted bind whose callback
    the host kept) stores nothing and drops nothing, but its ctx is unloading: it is barred from registering again
    unless a bound attempt of the same ctx and home remains, whose own callback bars it.
    """
    with _changed:
        if binding.state == "dead":
            ctx = ctx_ref() if ctx_ref is not None else None
            current = _bound.get(key)
            if ctx is not None and (current is None or current.state != "bound"):
                _remember_unloaded(ctx)
            return 0
        return _end(key, binding, unloaded=True)


def registered(home: str | os.PathLike, point: str) -> str | None:
    with _lock:
        held = _hooks.get((_home_key(home), point))
    return held[0] if held else None


def is_orchestrator(*, home: str | os.PathLike) -> bool:
    with _lock:
        return bool(_profiles.get(_home_key(home), ("", False))[1])


def current_profile(*, home: str | os.PathLike) -> str:
    with _lock:
        return _profiles.get(_home_key(home), ("", False))[0]


def _publish_profile(ctx, *, home: str, profile: str, is_orchestrator: bool) -> None:
    """nv-fleet-gates' own register(ctx): the two facts the accessors read for ``home``, until unload. The unload is
    bound first (a failed bind publishes nothing), and it drops only this call's own entry: after a reload with the
    same facts the old ctx's unload leaves the new ctx's entry in place."""
    token, unloaded = object(), []

    def _forget() -> None:
        with _lock:
            unloaded.append(True)
            held = _profiles.get(home)
            if held is not None and held[2] is token:
                del _profiles[home]

    ctx.on_unload(_forget)
    with _lock:
        if not unloaded:   # an unload that already ran (even inside on_unload) publishes nothing
            _profiles[home] = (profile, bool(is_orchestrator), token)


def _valid(point: str, value: Any) -> bool:
    if point in VETO_POINTS or point == "tool_result_rewrite":
        return value is None or isinstance(value, str)
    if point == "room_session_kind":
        return isinstance(value, str) and value in ROOM_KINDS
    if point == "own_post_threads":
        return isinstance(value, (set, frozenset)) and all(isinstance(v, str) for v in value)
    if point == "session_taint":
        return isinstance(value, bool)
    return value is None or isinstance(value, argparse.ArgumentParser)


def _on_error(point: str, owner: str, kwargs: dict[str, Any]) -> Any:
    if point in VETO_POINTS:
        return f"nv-fleet-gates: the {point} product hook of {owner} failed; refusing (fail closed)"
    if point == "room_session_kind":
        return "unknown" if kwargs.get("platform") == "api_server" else "no"
    if point == "own_post_threads":
        raise ProductHookError(f"the own_post_threads product hook of {owner} failed")
    if point == "session_taint":
        return True
    return None


def call(point: str, *, home: str, default: Any, **kwargs: Any) -> Any:
    """Internal to nv-fleet-gates: the registered callable's result for (home, point), else ``default``."""
    if point not in POINTS:
        raise ValueError(f"unknown nv-fleet-gates product-hook point {point!r}")
    home = os.fspath(home)
    with _lock:
        held = _hooks.get((home, point))
    if held is None:
        return default
    owner, fn, _binding = held
    try:
        value = fn(**kwargs, home=home)
    except Exception:
        logger.debug("nv-fleet-gates: product hook %s of %s raised", point, owner, exc_info=True)
        _log_once(home, point, owner, "raised", exc_info=True)
        return _on_error(point, owner, kwargs)
    if not _valid(point, value):
        _log_once(home, point, owner, f"returned {type(value).__name__}, outside the point's contract")
        return _on_error(point, owner, kwargs)
    if point == "own_post_threads":
        return frozenset(value)
    return value


def _log_once(home: str, point: str, owner: str, what: str, *, exc_info: bool = False) -> None:
    with _lock:
        if (home, point, owner) in _logged:
            return
        _logged.add((home, point, owner))
    logger.warning("nv-fleet-gates: product hook %s of %s %s (home %s)", point, owner, what, home,
                   exc_info=exc_info)


_canonical = sys.modules.setdefault(PUBLISHED_NAME, sys.modules[__name__])
if _canonical is not sys.modules[__name__]:
    for _name in ("API_VERSION", "POINTS", "VETO_POINTS", "ROOM_KINDS", "ProductHookError",
                  "register_product_hook", "unregister_product_hooks", "registered", "is_orchestrator",
                  "current_profile", "_publish_profile", "call"):
        # A copy from another plugin version may lack a name; keeping ours keeps this plugin loadable.
        globals()[_name] = getattr(_canonical, _name, globals()[_name])
