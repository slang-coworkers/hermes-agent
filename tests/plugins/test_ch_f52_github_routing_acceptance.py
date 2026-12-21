"""Behavior-contract acceptance tests for CH-F52 — GitHub webhook receiver and issue/PR routing.

The canonical GitHub ingress route set is authored into the DEFAULT (multiplexer) profile's
default_config and rendered by nv-coworker-compose into platforms.webhook.extra.routes; the built-in
WebhookAdapter routes each signed delivery to its bound profile. This suite proves (a) the rendered
route contract against the ADR-pinned CANONICAL_ROUTES and (b) end-to-end routing by feeding the
RENDERED routes into the core adapter, so a config key that no reader consumes cannot pass. The
canonical route fixture and the CI-gate route scripts are CONFIGURE artifacts rendered by
nv-coworker-compose onto already-capable core; the runbook is reviewed separately.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import shutil
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.webhook import WebhookAdapter
from hermes_cli.plugins import PluginManager

PLUGIN_KEY = "nv-coworker-compose"
PLUGIN_SRC = Path(__file__).resolve().parents[2] / "plugins" / PLUGIN_KEY
FIXTURE_SPEC = Path(__file__).parent / "fixtures" / "ch-f52" / "coworker-types.yaml"

DEFAULT_PROFILE = "default"
WEBHOOK_ROUTES_PATH = "platforms.webhook.extra.routes"
SERVED = ["default", "orchestrator", "reviewer", "fixer"]
MENTION_TOKEN = "@slang-orchestrator"

# The ADR-pinned canonical O1 route contract (ch-f52.md ## Design). This constant is the source of
# truth: the rendered config is asserted against it, so a consistently-wrong fixture cannot pass. `sentinel` is a per-route-unique repository.full_name that the behaviour tests
# post and then require in the dispatched event text (proves the route prompt templated the payload).
CANONICAL_ROUTES = {
    "gh-issues": {"profile": "orchestrator", "events": ["issues"],
                  "action_admits": ["opened", "reopened"], "sentinel": "slang-coworkers/repo-issues"},
    "gh-issue-comment": {"profile": "orchestrator", "events": ["issue_comment"],
                         "action_admits": ["created"], "sentinel": "slang-coworkers/repo-comment"},
    # LOOP-F40 gated reviewer route: carries the CI-gate script and NO prompt —
    # pr_ci_gate.py parks a blocked review card and returns [SILENT]; it never
    # dispatches a run on the pull_request event itself.
    "gh-pull-request": {"profile": "reviewer", "events": ["pull_request"],
                        "action_admits": ["opened", "reopened", "synchronize", "ready_for_review"],
                        "sentinel": "slang-coworkers/repo-pr",
                        "script": "pr_ci_gate.py", "prompt_required": False},
    "gh-pr-review": {"profile": "fixer", "events": ["pull_request_review"],
                     "action_admits": ["submitted"], "sentinel": "slang-coworkers/repo-review"},
    # LOOP-F40: check_gate.py promotes the current-head card on a CI success
    # ([SILENT]) and returns the payload on a non-success, so the fixer prompt
    # still dispatches on red — the route carries both its prompt and the script.
    "gh-check-suite": {"profile": "fixer", "events": ["check_suite"],
                       "action_admits": ["completed"], "sentinel": "slang-coworkers/repo-check",
                       "script": "check_gate.py"},
    # LOOP-F40 human-invited post-back: the ONE route permitted to carry
    # deliver: github_comment (AC-CH-F52-3 is relaxed for exactly this route).
    "gh-pr-review-invite": {"profile": "reviewer", "events": ["issue_comment"],
                            "action_admits": ["created"], "sentinel": "slang-coworkers/repo-invite",
                            "deliver": "github_comment"},
}


# ── Render helpers ──
def _dig(mapping, dotted):
    node = mapping
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return (False, None)
        node = node[key]
    return (True, node)


def _write_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-root" / "hermes-home"
    plugins_dir = home / "plugins"
    plugins_dir.mkdir(parents=True)
    shutil.copytree(PLUGIN_SRC, plugins_dir / PLUGIN_KEY)
    (home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": [PLUGIN_KEY]}}), encoding="utf-8"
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
    return loaded


def _config(profile_dir):
    return yaml.safe_load((Path(profile_dir) / "config.yaml").read_text(encoding="utf-8"))


def _rendered_default_routes(tmp_path, monkeypatch):
    """Render the fixture; return (rendered_profiles, default_route_mapping)."""
    loaded = _load(tmp_path, monkeypatch)
    rendered = loaded.module.compose(str(FIXTURE_SPEC), str(tmp_path / "out"))
    cfg = _config(rendered[DEFAULT_PROFILE])
    webhook = _dig(cfg, "platforms.webhook")[1]
    # An undeployable rendered config (webhook disabled) must not pass as routed ingress.
    assert isinstance(webhook, dict) and webhook.get("enabled") is True
    found, routes = _dig(cfg, WEBHOOK_ROUTES_PATH)
    assert found and isinstance(routes, dict) and routes
    return rendered, routes


def _action_filter(route):
    filt = route.get("filters")
    specs = filt if isinstance(filt, list) else [filt] if filt else []
    return next(s for s in specs if isinstance(s, dict) and s.get("field") == "action")


def _assert_route_contract(routes, name):
    spec = CANONICAL_ROUTES[name]
    route = routes[name]
    assert route["profile"] == spec["profile"]
    assert route["events"] == spec["events"]
    assert set(_action_filter(route)["in"]) == set(spec["action_admits"])
    assert isinstance(route["secret"], str) and route["secret"]
    if spec.get("script"):
        # LOOP-F40: a CI-gate route's contract is the script name, not a prompt.
        assert route.get("script") == spec["script"]
    if spec.get("prompt_required", True):
        assert isinstance(route["prompt"], str) and route["prompt"].strip()
        # The prompt must template the payload, not hard-code a value: the behaviour
        # tests post repository.full_name and require it in the dispatched text.
        assert "{repository.full_name}" in route["prompt"]
        assert isinstance(route["skills"], list) and route["skills"]
    else:
        # A [SILENT] gated route must NOT carry an immediate-dispatch prompt.
        assert not route.get("prompt")
    return route


# ── Webhook harness helpers ──
def _github_sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _multiplex_app(monkeypatch, tmp_path, routes: dict):
    """Wire a WebhookAdapter over `routes` into a real multiplexed GatewayRunner serving the SERVED
    profiles (default = HERMES_HOME, the rest under its profiles/, where install_distribution puts
    them) and capture what each profile authority admits; admitted runs are never executed.
    Returns (app, captured)."""
    from gateway import run
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.run_runtime import initialize_gateway_runtime
    from gateway.run_runtime_listener import start_gateway_runtime_api
    from gateway.runtime_ownership import process_ownership
    from gateway.session_authorities import all_authorities
    from hermes_constants import get_hermes_home

    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={"host": "127.0.0.1", "port": 0, "routes": routes}))
    captured = []
    root = get_hermes_home()
    homes = [(name, root if name == "default" else root / "profiles" / name) for name in SERVED]
    for _, home in homes:
        home.mkdir(parents=True, exist_ok=True)

    async def _api(_runner):
        return SimpleNamespace(api_origin="http://127.0.0.1:1")

    # v0.23.6: hermes_state.DEFAULT_DB_PATH is no longer a pinned module constant (conftest no longer
    # freezes it); each profile's store resolves at call time from its own scope, which is what the
    # old un-pin to _IMPORT_DEFAULT_DB_PATH restored.
    monkeypatch.setattr(run, "_load_gateway_config", lambda *a: {"platform_toolsets": {"cli": []}})
    monkeypatch.setattr("gateway.run_api.start_gateway_api", _api)
    served = {}

    async def start(app):
        config = GatewayConfig(sessions_dir=tmp_path / "sessions")
        config.multiplex_profiles = True
        config._runtime_profile_homes = tuple(homes)
        runner = served["runner"] = GatewayRunner(config)
        process_ownership.reserve([home for _, home in homes])
        await initialize_gateway_runtime(runner)
        await start_gateway_runtime_api(runner)
        adapter.gateway_runner = runner
        runner.adapters[Platform.WEBHOOK] = adapter
        runner._wire_adapter_handlers(adapter)
        for authority in all_authorities(runner):
            authority._schedule = lambda ref: None
            original = authority.admit_native

            async def capture(event, _original=original):
                receipt = await _original(event)
                captured.append(event)
                return receipt

            authority.admit_native = capture

    async def cleanup(app):
        for task in list(adapter._background_tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        for authority in all_authorities(served["runner"]):
            authority.persistence.close()  # v0.23.6: the authority's store handle (was .db)
        for _, home in homes:
            process_ownership.release(home)

    app = web.Application(client_max_size=adapter._max_body_bytes)
    app.router.add_post("/p/{profile}/webhooks/{route_name}", adapter._handle_webhook)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    app.on_startup.append(start)
    app.on_cleanup.append(cleanup)
    return app, captured


async def _await_dispatch(captured, n=1, timeout=1.0):
    """Bounded deterministic wait for the fire-and-forget background dispatch (webhook.py:974)."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while len(captured) < n and loop.time() < deadline:
        await asyncio.sleep(0.01)
    return captured


async def _post(cli, path, body: bytes, event, secret=None, delivery="d-1", signed=True):
    headers = {"Content-Type": "application/json", "X-GitHub-Event": event, "X-GitHub-Delivery": delivery}
    if signed and secret is not None:
        headers["X-Hub-Signature-256"] = _github_sig(body, secret)
    return await cli.post(path, data=body, headers=headers)


# ─────────────────────────── AC-CH-F52-1 ───────────────────────────
def test_ac_ch_f52_1(tmp_path, monkeypatch):
    """The rendered DEFAULT-profile config declares an issues route bound profile: orchestrator,
    filtered on events:[issues] and a payload action filter admitting only opened/reopened, with its
    own non-empty secret, a non-empty prompt and a non-empty skills list."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    route = _assert_route_contract(routes, "gh-issues")
    admits = _action_filter(route)["in"]
    assert "closed" not in admits and "edited" not in admits


# ─────────────────────────── AC-CH-F52-2 ───────────────────────────
@pytest.mark.parametrize("name", ["gh-pull-request", "gh-pr-review", "gh-check-suite"])
def test_ac_ch_f52_2(tmp_path, monkeypatch, name):
    """The rendered DEFAULT-profile config declares pull-request -> reviewer and review + check ->
    fixer, each with its own non-empty secret and its exact events + action filter. gh-pull-request
    is a gated route (script pr_ci_gate.py, no prompt); gh-check-suite carries check_gate.py and its
    fixer-wake prompt; gh-pr-review is a bare prompt route."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    _assert_route_contract(routes, name)


# ─────────────────────────── AC-CH-F52-3 ───────────────────────────
def test_ac_ch_f52_3(tmp_path, monkeypatch):
    """No AUTONOMOUS O1 ingress route uses deliver: github_comment. The single human-invited
    gh-pr-review-invite route is the sole exception (authorized by the human's mention, a declarative
    route filter); every other route is barred — attributable autonomous post-backs are the owning
    bot's own gated gh."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    offenders = [name for name, r in routes.items() if r.get("deliver") == "github_comment"]
    assert offenders == ["gh-pr-review-invite"]


# ─────────────────────────── AC-CH-F52-4 ───────────────────────────
def test_ac_ch_f52_4(tmp_path, monkeypatch):
    """The DEFAULT ingress is complete and isolated: the rendered route-name set equals exactly the
    six canonical routes, their secrets are pairwise distinct, the DEFAULT webhook platform is
    enabled, and no coworker profile declares a webhook route or enables the webhook platform."""
    rendered, routes = _rendered_default_routes(tmp_path, monkeypatch)
    assert set(routes) == set(CANONICAL_ROUTES)
    secrets = [r["secret"] for r in routes.values()]
    assert len(set(secrets)) == len(secrets)
    for name, pdir in rendered.items():
        if name == DEFAULT_PROFILE:
            continue
        webhook = (_config(pdir).get("platforms") or {}).get("webhook")
        if isinstance(webhook, dict):
            assert not webhook.get("enabled")
            assert not (webhook.get("extra") or {}).get("routes")


# ─────────────────────────── AC-CH-F52-5 ───────────────────────────
@pytest.mark.asyncio
async def test_ac_ch_f52_5(tmp_path, monkeypatch):
    """A signed GitHub issues delivery with action: opened POSTed to /p/orchestrator/webhooks/<route>
    dispatches exactly once (a duplicate delivery id yields 200 duplicate, no second dispatch) to a
    run bound to orchestrator, with the prompt rendered from the payload."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    name = "gh-issues"
    route = routes[name]
    sentinel = CANONICAL_ROUTES[name]["sentinel"]
    app, captured = _multiplex_app(monkeypatch, tmp_path, routes)
    payload = {"action": "opened", "issue": {"number": 42, "title": "Boom"},
               "repository": {"full_name": sentinel}}
    body = json.dumps(payload).encode()
    async with TestClient(TestServer(app)) as cli:
        first = await _post(cli, f"/p/orchestrator/webhooks/{name}", body, "issues", route["secret"], delivery="gh-1")
        assert first.status == 202
        dup = await _post(cli, f"/p/orchestrator/webhooks/{name}", body, "issues", route["secret"], delivery="gh-1")
        assert dup.status == 200 and (await dup.json()).get("status") == "duplicate"
        await _await_dispatch(captured, 1)
    assert len(captured) == 1
    assert captured[0].source.profile == "orchestrator"
    assert sentinel in captured[0].text


# ─────────────────────────── AC-CH-F52-6 ───────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("name,event,action", [
    ("gh-pr-review", "pull_request_review", "submitted"),
])
async def test_ac_ch_f52_6(tmp_path, monkeypatch, name, event, action):
    """A signed delivery for a bare prompt route POSTed to its bound /p/<profile>/ endpoint
    dispatches exactly one run to the expected profile (pull_request_review -> fixer) with the route
    prompt rendered over the payload. (The CI-gated pull_request and check_suite routes are covered by
    test_ac_ch_f52_6_gated.)"""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    route = routes[name]
    profile = CANONICAL_ROUTES[name]["profile"]
    sentinel = CANONICAL_ROUTES[name]["sentinel"]
    app, captured = _multiplex_app(monkeypatch, tmp_path, routes)
    payload = {"action": action, "repository": {"full_name": sentinel},
               "pull_request": {"number": 7, "title": "PR"}, "check_suite": {"conclusion": "failure"}}
    body = json.dumps(payload).encode()
    async with TestClient(TestServer(app)) as cli:
        resp = await _post(cli, f"/p/{profile}/webhooks/{name}", body, event, route["secret"])
        assert resp.status == 202
        await _await_dispatch(captured, 1)
    assert len(captured) == 1
    assert captured[0].source.profile == profile
    assert sentinel in captured[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("name,event,action,conclusion,profile,expect_dispatch", [
    ("gh-pull-request", "pull_request", "opened", None, "reviewer", False),
    ("gh-check-suite", "check_suite", "completed", "failure", "fixer", True),
])
async def test_ac_ch_f52_6_gated(tmp_path, monkeypatch, name, event, action, conclusion, profile, expect_dispatch):
    """The two CI-gated routes run their rendered route script (installed with the bound profile at
    its $HERMES_HOME/scripts, where the resolver looks under /p/<profile>/) end-to-end through the
    adapter subprocess: a pull_request delivery parks a blocked reviewer card and stays silent
    (200 ignored, no dispatch); a failed check_suite delivery returns the payload and dispatches the
    fixer (202, one run). This exercises the __main__ shim; the park/promote gate state transitions
    are proven directly in test_loop_f40_acceptance."""
    import sqlite3

    from hermes_cli.kanban_db import kanban_db_path
    from hermes_cli.profile_distribution import install_distribution

    rendered, routes = _rendered_default_routes(tmp_path, monkeypatch)
    route = routes[name]
    assert route.get("script")  # the CI-gate script is what makes this route gated
    # Install the bound profile from its rendered distribution, as onboarding does; the adapter
    # runs the script inside that profile's scope, so the resolver looks in ITS scripts/.
    install_distribution(rendered[profile], name=profile, force=True)
    sentinel = CANONICAL_ROUTES[name]["sentinel"]
    app, captured = _multiplex_app(monkeypatch, tmp_path, routes)
    payload = {"action": action, "repository": {"full_name": sentinel},
               "pull_request": {"number": 4242, "head": {"sha": "a" * 40}},
               "check_suite": {"conclusion": conclusion, "head_sha": "a" * 40,
                               "pull_requests": [{"number": 4242}]}}
    body = json.dumps(payload).encode()
    async with TestClient(TestServer(app)) as cli:
        resp = await _post(cli, f"/p/{profile}/webhooks/{name}", body, event, route["secret"], delivery=f"gated-{name}")
        if expect_dispatch:
            assert resp.status == 202
            await _await_dispatch(captured, 1)
            assert len(captured) == 1
            assert captured[0].source.profile == profile
        else:
            assert resp.status == 200
            assert (await resp.json()).get("status") == "ignored"
            await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
            assert captured == []
    if not expect_dispatch:
        # "ignored" is also what a missing script yields, so prove the script ran: it parked the
        # per-head review card, blocked and assigned to the reviewer, on the shared board.
        board = kanban_db_path()
        assert board.is_file(), f"the reviewer route script never ran: no kanban board at {board}"
        con = sqlite3.connect(str(board))
        try:
            card = con.execute(
                "SELECT status, assignee FROM tasks WHERE idempotency_key = ?",
                (f"loop-f40-review:{sentinel}#4242:{'a' * 40}",),
            ).fetchone()
        finally:
            con.close()
        assert card == ("blocked", "reviewer")


# ─────────────────────────── AC-CH-F52-7 ───────────────────────────
@pytest.mark.asyncio
async def test_ac_ch_f52_7(tmp_path, monkeypatch, caplog):
    """The ingress fails closed: an invalid signature and an absent signature are each refused with the
    release's uniform unknown-route 404 (upstream 90ad8bbc80: a bad signature must not let a caller
    enumerate configured routes, so the answer is byte-identical to a route that does not exist), and a
    route with no effective secret returns 403; none dispatches, each rejection is logged."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    name = "gh-issues"
    route = routes[name]
    body = json.dumps({"action": "opened", "issue": {"number": 1, "title": "x"}}).encode()

    caplog.clear()
    app, captured = _multiplex_app(monkeypatch, tmp_path, routes)
    with caplog.at_level(logging.WARNING):
        async with TestClient(TestServer(app)) as cli:
            resp = await cli.post(
                f"/p/orchestrator/webhooks/{name}", data=body,
                headers={"Content-Type": "application/json", "X-GitHub-Event": "issues",
                         "X-GitHub-Delivery": "d-bad", "X-Hub-Signature-256": "sha256=deadbeef"},
            )
            assert resp.status == 404
            assert await resp.json() == {"error": f"Unknown route: {name}"}
            await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured == []
    assert any("Invalid signature for route" in r.getMessage() for r in caplog.records)

    caplog.clear()
    app_b, captured_b = _multiplex_app(monkeypatch, tmp_path, routes)
    with caplog.at_level(logging.WARNING):
        async with TestClient(TestServer(app_b)) as cli:
            resp = await _post(cli, f"/p/orchestrator/webhooks/{name}", body, "issues", delivery="d-ns", signed=False)
            assert resp.status == 404
            assert await resp.json() == {"error": f"Unknown route: {name}"}
            await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured_b == []
    assert any("Invalid signature for route" in r.getMessage() for r in caplog.records)

    caplog.clear()
    no_secret_routes = {name: {**route, "secret": ""}}
    app_c, captured_c = _multiplex_app(monkeypatch, tmp_path, no_secret_routes)
    with caplog.at_level(logging.ERROR):
        async with TestClient(TestServer(app_c)) as cli:
            resp = await cli.post(
                f"/p/orchestrator/webhooks/{name}", data=body,
                headers={"Content-Type": "application/json", "X-GitHub-Event": "issues",
                         "X-GitHub-Delivery": "d-nosec"},
            )
            assert resp.status == 403
            await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured_c == []
    assert any("HMAC secret is missing, blank, or not a string" in r.getMessage() for r in caplog.records)


# ─────────────────────────── AC-CH-F52-8 ───────────────────────────
@pytest.mark.asyncio
async def test_ac_ch_f52_8(tmp_path, monkeypatch):
    """A delivery outside the issues route's scope is not dispatched: a non-matching X-GitHub-Event
    (ping) is ignored, a non-admitted action (closed) is ignored, a request to a different profile
    prefix (/p/reviewer/) is rejected 404, and the bare /webhooks/<route> path is rejected 404 —
    none produces a dispatch."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    name = "gh-issues"
    secret = routes[name]["secret"]

    app, captured = _multiplex_app(monkeypatch, tmp_path, routes)
    async with TestClient(TestServer(app)) as cli:
        body = json.dumps({"action": "opened"}).encode()
        resp = await _post(cli, f"/p/orchestrator/webhooks/{name}", body, "ping", secret, delivery="d-ev")
        assert resp.status == 200 and (await resp.json()).get("status") == "ignored"
        await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured == []

    app_b, captured_b = _multiplex_app(monkeypatch, tmp_path, routes)
    async with TestClient(TestServer(app_b)) as cli:
        body = json.dumps({"action": "closed", "issue": {"number": 9, "title": "z"}}).encode()
        resp = await _post(cli, f"/p/orchestrator/webhooks/{name}", body, "issues", secret, delivery="d-act")
        assert resp.status == 200 and (await resp.json()).get("status") == "ignored"
        await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured_b == []

    app_c, captured_c = _multiplex_app(monkeypatch, tmp_path, routes)
    async with TestClient(TestServer(app_c)) as cli:
        body = json.dumps({"action": "opened", "issue": {"number": 9, "title": "z"}}).encode()
        resp = await _post(cli, f"/p/reviewer/webhooks/{name}", body, "issues", secret, delivery="d-prof")
        assert resp.status == 404
        await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured_c == []

    app_d, captured_d = _multiplex_app(monkeypatch, tmp_path, routes)
    async with TestClient(TestServer(app_d)) as cli:
        body = json.dumps({"action": "opened", "issue": {"number": 9, "title": "z"}}).encode()
        resp = await _post(cli, f"/webhooks/{name}", body, "issues", secret, delivery="d-bare")
        assert resp.status == 404
        await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured_d == []


# ─────────────────────────── AC-CH-F52-9 ───────────────────────────
@pytest.mark.asyncio
async def test_ac_ch_f52_9(tmp_path, monkeypatch):
    """The mention gate works: the rendered issue-comment route carries a declarative mention filter,
    an issue_comment whose body lacks the bot mention is ignored (no dispatch), and one whose body
    contains the mention is dispatched to the bound profile."""
    _, routes = _rendered_default_routes(tmp_path, monkeypatch)
    name = "gh-issue-comment"
    route = _assert_route_contract(routes, name)
    profile = CANONICAL_ROUTES[name]["profile"]
    sentinel = CANONICAL_ROUTES[name]["sentinel"]
    filt = route["filters"]
    specs = filt if isinstance(filt, list) else [filt]
    mention_spec = next(s for s in specs if s.get("field") == "comment.body")
    assert MENTION_TOKEN in (mention_spec.get("contains") or mention_spec.get("regex") or "")

    app, captured = _multiplex_app(monkeypatch, tmp_path, routes)
    async with TestClient(TestServer(app)) as cli:
        body = json.dumps({"action": "created", "comment": {"body": "no ping here"},
                           "issue": {"number": 5, "title": "t"}, "repository": {"full_name": sentinel}}).encode()
        resp = await _post(cli, f"/p/{profile}/webhooks/{name}", body, "issue_comment", route["secret"], delivery="c-1")
        assert resp.status == 200 and (await resp.json()).get("status") == "ignored"
        await asyncio.sleep(0.05)  # health: allow HX013 -- the assert below is that nothing was dispatched, which no event signals; the window lets a wrongly scheduled dispatch land first
    assert captured == []

    app_b, captured_b = _multiplex_app(monkeypatch, tmp_path, routes)
    async with TestClient(TestServer(app_b)) as cli:
        body = json.dumps({"action": "created", "comment": {"body": f"hey {MENTION_TOKEN} please look"},
                           "issue": {"number": 5, "title": "t"}, "repository": {"full_name": sentinel}}).encode()
        resp = await _post(cli, f"/p/{profile}/webhooks/{name}", body, "issue_comment", route["secret"], delivery="c-2")
        assert resp.status == 202
        await _await_dispatch(captured_b, 1)
    assert len(captured_b) == 1
    assert captured_b[0].source.profile == profile
    assert sentinel in captured_b[0].text
