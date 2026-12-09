"""nv-fleet-gates product-hook registry: the contract cases the acceptance test does not drive through a gate."""

from __future__ import annotations

import argparse
import importlib.util
import sys
import threading
import time
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[2] / "plugins" / "nv-fleet-gates" / "product_hooks.py"
PUBLISHED = "nv_fleet_gates_product_hooks"


class _Ctx:
    def __init__(self, plugin_id: str):
        self.plugin_id = plugin_id
        self.unloads = []

    def on_unload(self, callback):
        self.unloads.append(callback)
        return callback

    def unload(self):
        for callback in reversed(self.unloads):
            callback()


def _copy(name: str):
    spec = importlib.util.spec_from_file_location(name, MODULE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    sys.modules.pop(PUBLISHED, None)
    module = _copy("nv_fleet_gates_product_hooks_test_a")
    yield module
    sys.modules.pop(PUBLISHED, None)
    sys.modules.pop("nv_fleet_gates_product_hooks_test_a", None)
    sys.modules.pop("nv_fleet_gates_product_hooks_test_b", None)


def _home(tmp_path) -> str:
    return str((tmp_path / "home").resolve())


def test_a_second_owner_is_refused_with_both_owners_named(hooks):
    hooks.register_product_hook(_Ctx("first-owner"), "early_veto", lambda **_: None)
    with pytest.raises(ValueError) as err:
        hooks.register_product_hook(_Ctx("second-owner"), "early_veto", lambda **_: None)
    assert "first-owner" in str(err.value) and "second-owner" in str(err.value)


def test_a_later_copy_delegates_to_the_published_registry(hooks, tmp_path):
    assert sys.modules[PUBLISHED] is hooks
    later = _copy("nv_fleet_gates_product_hooks_test_b")
    later.register_product_hook(_Ctx("owner"), "policy_veto", lambda **_: "no")
    assert hooks.registered(_home(tmp_path), "policy_veto") == "owner"
    assert later.call("policy_veto", home=_home(tmp_path), default=None) == "no"


def test_the_callable_gets_keyword_arguments_plus_home(hooks, tmp_path):
    seen = {}

    def fn(**kwargs):
        seen.update(kwargs)

    hooks.register_product_hook(_Ctx("owner"), "delivery_veto", fn)
    assert hooks.call("delivery_veto", home=_home(tmp_path), default=None, tool_name="read_file") is None
    assert seen == {"tool_name": "read_file", "home": _home(tmp_path)}


@pytest.mark.parametrize(
    "point,bad,platform,expected",
    [
        ("tool_result_rewrite", 7, None, None),
        ("room_session_kind", "maybe", "api_server", "unknown"),
        ("room_session_kind", "maybe", "cli", "no"),
        ("room_session_kind", [], "api_server", "unknown"),
        ("room_session_kind", [], "cli", "no"),
        ("forge_cli_parser", "not a parser", None, None),
        ("session_taint", "not a bool", None, True),
        ("session_taint", 0, None, True),
    ],
)
def test_an_out_of_contract_return_takes_the_points_error_path(hooks, tmp_path, point, bad, platform, expected):
    hooks.register_product_hook(_Ctx("owner"), point, lambda **_: bad)
    assert hooks.call(point, home=_home(tmp_path), default="default", platform=platform) == expected


@pytest.mark.parametrize("point", ["early_veto", "policy_veto", "delivery_veto"])
def test_a_raising_veto_returns_a_refusal(hooks, tmp_path, point):
    def boom(**_):
        raise RuntimeError("probe")

    hooks.register_product_hook(_Ctx("owner"), point, boom)
    refusal = hooks.call(point, home=_home(tmp_path), default=None)
    assert isinstance(refusal, str) and refusal and "probe" not in refusal


def test_own_post_threads_fails_closed_and_normalises_to_a_frozenset(hooks, tmp_path):
    ctx = _Ctx("owner")
    hooks.register_product_hook(ctx, "own_post_threads", lambda **_: {"C1:1.2"})
    assert hooks.call("own_post_threads", home=_home(tmp_path), default=frozenset()) == frozenset({"C1:1.2"})
    hooks.register_product_hook(ctx, "own_post_threads", lambda **_: ["C1:1.2"])
    with pytest.raises(hooks.ProductHookError):
        hooks.call("own_post_threads", home=_home(tmp_path), default=frozenset())


def test_a_parser_return_is_kept(hooks, tmp_path):
    parser = argparse.ArgumentParser(add_help=False)
    hooks.register_product_hook(_Ctx("owner"), "forge_cli_parser", lambda **_: parser)
    assert hooks.call("forge_cli_parser", home=_home(tmp_path), default=None) is parser


def test_an_unloaded_profile_reads_as_no_profile(hooks, tmp_path):
    ctx = _Ctx("nv-fleet-gates")
    hooks._publish_profile(ctx, home=_home(tmp_path), profile="orch", is_orchestrator=True)
    assert hooks.current_profile(home=tmp_path / "home") == "orch" and hooks.is_orchestrator(home=_home(tmp_path))
    ctx.unload()
    assert hooks.current_profile(home=_home(tmp_path)) == "" and hooks.is_orchestrator(home=_home(tmp_path)) is False


def test_session_taint_is_a_bool_and_fails_closed(hooks, tmp_path):
    """No product: the caller's default. A product's bool as given; a raise answers tainted (a write is refused)."""
    assert hooks.call("session_taint", home=_home(tmp_path), default=None, session_id="s") is None
    ctx = _Ctx("owner")
    hooks.register_product_hook(ctx, "session_taint", lambda **_: False)
    assert hooks.call("session_taint", home=_home(tmp_path), default=None, session_id="s") is False

    def boom(**_):
        raise RuntimeError("probe")

    hooks.register_product_hook(ctx, "session_taint", boom)
    assert hooks.call("session_taint", home=_home(tmp_path), default=None, session_id="s") is True


@pytest.mark.parametrize("plugin_id", ["", "   ", None, 7, "absent"])
def test_a_registration_without_an_owner_is_refused(hooks, tmp_path, plugin_id):
    ctx = _Ctx(plugin_id)
    if plugin_id == "absent":
        del ctx.plugin_id
    with pytest.raises(ValueError):
        hooks.register_product_hook(ctx, "early_veto", lambda **_: "refused")
    assert hooks.registered(_home(tmp_path), "early_veto") is None
    assert hooks.call("early_veto", home=_home(tmp_path), default=None) is None
    assert ctx.unloads == []
    assert hooks.unregister_product_hooks(ctx) == 0


def test_one_unload_callback_per_ctx_and_it_drops_what_that_ctx_holds(hooks, tmp_path):
    ctx = _Ctx("owner")
    hooks.register_product_hook(ctx, "early_veto", lambda **_: "a")
    hooks.register_product_hook(ctx, "policy_veto", lambda **_: "b")
    hooks.register_product_hook(ctx, "early_veto", lambda **_: "c")
    assert len(ctx.unloads) == 1
    ctx.unload()
    assert hooks.registered(_home(tmp_path), "early_veto") is None
    assert hooks.registered(_home(tmp_path), "policy_veto") is None


def test_an_old_ctx_unloaded_after_a_reload_keeps_the_new_registrations(hooks, tmp_path):
    old, new = _Ctx("owner"), _Ctx("owner")
    hooks.register_product_hook(old, "early_veto", lambda **_: "old")
    hooks.register_product_hook(old, "policy_veto", lambda **_: "old only")
    hooks.register_product_hook(new, "early_veto", lambda **_: "new")    # the same owner replaces
    old.unload()
    assert hooks.call("early_veto", home=_home(tmp_path), default=None) == "new"
    assert hooks.registered(_home(tmp_path), "policy_veto") is None      # what only the old ctx held goes with it
    new.unload()
    assert hooks.registered(_home(tmp_path), "early_veto") is None


def test_a_failed_unload_binding_registers_nothing(hooks, tmp_path):
    class _Broken(_Ctx):
        def on_unload(self, callback):
            raise RuntimeError("no unload support")

    with pytest.raises(RuntimeError, match="no unload support"):
        hooks.register_product_hook(_Broken("owner"), "early_veto", lambda **_: "x")
    assert hooks.registered(_home(tmp_path), "early_veto") is None
    working = _Ctx("owner")
    hooks.register_product_hook(working, "early_veto", lambda **_: "y")
    assert hooks.call("early_veto", home=_home(tmp_path), default=None) == "y"
    assert len(working.unloads) == 1


def test_a_ctx_that_unloads_while_registering_stores_nothing(hooks, tmp_path):
    class _Unloading(_Ctx):
        def on_unload(self, callback):
            callback()     # the host unloaded this ctx before the registration finished

    with pytest.raises(RuntimeError):
        hooks.register_product_hook(_Unloading("owner"), "early_veto", lambda **_: "x")
    assert hooks.registered(_home(tmp_path), "early_veto") is None


def test_a_ctx_whose_load_timed_out_stores_nothing(hooks, tmp_path):
    class _Abandoned(_Ctx):
        _load_abandoned = True

        def on_unload(self, callback):
            return None    # the host ignores registrations after a load timeout

    with pytest.raises(RuntimeError):
        hooks.register_product_hook(_Abandoned("owner"), "early_veto", lambda **_: "x")
    assert hooks.registered(_home(tmp_path), "early_veto") is None


def test_an_unloaded_ctx_cannot_register_again(hooks, tmp_path):
    old = _Ctx("owner")
    hooks.register_product_hook(old, "early_veto", lambda **_: "old")
    old.unload()
    with pytest.raises(RuntimeError):
        hooks.register_product_hook(old, "early_veto", lambda **_: "stale")
    assert hooks.registered(_home(tmp_path), "early_veto") is None
    new = _Ctx("owner")
    hooks.register_product_hook(new, "early_veto", lambda **_: "new")
    with pytest.raises(RuntimeError):
        hooks.register_product_hook(old, "early_veto", lambda **_: "stale")
    assert hooks.call("early_veto", home=_home(tmp_path), default=None) == "new"


class _HeldCtx(_Ctx):
    """A ctx whose first on_unload waits for ``release`` and then raises when ``fail`` is set."""

    def __init__(self, plugin_id: str, fail: bool = False):
        super().__init__(plugin_id)
        self.entered, self.release, self.fail, self.calls = threading.Event(), threading.Event(), fail, 0

    def on_unload(self, callback):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            assert self.release.wait(10)
            if self.fail:
                raise RuntimeError("bind failed")
        return super().on_unload(callback)


def _in_thread(fn, *args):
    out = {}

    def run():
        try:
            out["value"] = fn(*args)
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def test_a_concurrent_registration_publishes_only_once_the_ctx_is_bound(hooks, tmp_path):
    ctx = _HeldCtx("owner", fail=True)
    first, first_out = _in_thread(hooks.register_product_hook, ctx, "early_veto", lambda **_: "a")
    assert ctx.entered.wait(10)
    second, second_out = _in_thread(hooks.register_product_hook, ctx, "policy_veto", lambda **_: "b")
    time.sleep(0.3)
    assert hooks.registered(_home(tmp_path), "policy_veto") is None     # not published while the bind is pending
    ctx.release.set()
    first.join(10)
    second.join(10)
    assert isinstance(first_out.get("error"), RuntimeError)                 # the failed bind stored nothing
    assert "error" not in second_out                                       # the waiter bound the ctx itself
    assert hooks.registered(_home(tmp_path), "early_veto") is None
    assert hooks.call("policy_veto", home=_home(tmp_path), default=None) == "b"
    assert len(ctx.unloads) == 1
    ctx.unload()
    assert hooks.registered(_home(tmp_path), "policy_veto") is None


def test_an_older_load_finishing_late_never_overwrites_a_later_one(hooks, tmp_path):
    old, new = _HeldCtx("owner"), _Ctx("owner")
    late, late_out = _in_thread(hooks.register_product_hook, old, "early_veto", lambda **_: "old")
    assert old.entered.wait(10)
    hooks.register_product_hook(new, "early_veto", lambda **_: "new")
    old.release.set()
    late.join(10)
    assert isinstance(late_out.get("error"), RuntimeError)
    assert hooks.call("early_veto", home=_home(tmp_path), default=None) == "new"
    old.unload()
    assert hooks.call("early_veto", home=_home(tmp_path), default=None) == "new"


def test_registering_from_inside_the_ctx_s_own_binding_is_refused(hooks, tmp_path):
    class _Reentrant(_Ctx):
        def on_unload(self, callback):
            hooks.register_product_hook(self, "policy_veto", lambda **_: "inner")
            return super().on_unload(callback)

    with pytest.raises(RuntimeError):
        hooks.register_product_hook(_Reentrant("owner"), "early_veto", lambda **_: "outer")
    assert hooks.registered(_home(tmp_path), "early_veto") is None
    assert hooks.registered(_home(tmp_path), "policy_veto") is None
