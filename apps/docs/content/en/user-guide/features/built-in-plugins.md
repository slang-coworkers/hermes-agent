---
sidebar_position: 12
sidebar_label: "Built-in Plugins"
title: "Built-in Plugins"
description: "Plugins shipped with Hermes Agent that run automatically via lifecycle hooks — disk-cleanup and friends"
---

# Built-in Plugins

Hermes ships a small set of plugins bundled with the repository. They live under `<repo>/plugins/<name>/` and load automatically alongside user-installed plugins in `~/.hermes/plugins/`. They use the same plugin surface as third-party plugins — hooks, tools, slash commands — just maintained in-tree.

See the [Plugins](./plugins.md) page for the general plugin system, and [Build a Hermes Plugin](../../developer-guide/plugins/index.md) to write your own.

## How discovery works

The `PluginManager` scans four sources, in order:

1. **Bundled** — `<repo>/plugins/<name>/` (what this page documents)
2. **User** — `~/.hermes/plugins/<name>/`
3. **Project** — `./.hermes/plugins/<name>/` (requires `HERMES_ENABLE_PROJECT_PLUGINS=1`)
4. **Pip entry points** — `hermes_agent.plugins`

On name collision, later sources win — a user plugin named `disk-cleanup` would replace the bundled one.

`plugins/memory/` and `plugins/context_engine/` are deliberately excluded from bundled scanning. Those directories use their own discovery paths because memory providers and context engines are single-select providers configured through `hermes memory setup` / `context.engine` in config.

## Bundled plugins are opt-in

Bundled plugins ship disabled. Discovery finds them (they appear in `hermes plugins list` and the interactive `hermes plugins` UI), but none load until you explicitly enable them:

```bash
hermes plugins enable disk-cleanup
```

Or via `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - disk-cleanup
```

This is the same mechanism user-installed plugins use. In-repo **bundled** plugins (`<repo>/plugins/`) are never auto-enabled — not on fresh install, not on upgrade. You always opt in explicitly.

By contrast, **default catalog plugins** — official or verified entries in `plugin-catalog/` marked `default: true` (such as the official `hermes-mobile-app-connector` plugin for Hermes Mobile push notifications) — are installed and enabled once automatically during install, `hermes update`, or agent creation unless `security.allow_lazy_installs` is disabled. Disabling or removing a default catalog plugin is remembered across later updates; see [Plugin Catalog](./plugin-catalog.md) for details.

To turn a bundled plugin off again:

```bash
hermes plugins disable disk-cleanup
# or: remove it from plugins.enabled in config.yaml
```

## Currently shipped

The repo ships these bundled plugins under `plugins/`. All are opt-in — enable them via `hermes plugins enable <name>`.

| Plugin | Kind | Purpose |
|---|---|---|
| `disk-cleanup` | hooks + slash command | Auto-track ephemeral files and clean them on session end |
| `security-guidance` | hooks | Pattern-match dangerous code on `write_file`/`patch` and append a security warning (or block) — 25 rules (Apache-2.0 fork of Anthropic's `claude-plugins-official` patterns) |
| `image_gen/openai` | image backend | OpenAI GPT Image 2 and 2.5 Flare/Sunburst generation and editing (API key) |
| `image_gen/openai-codex` | image backend | OpenAI image generation via Codex OAuth |
| `image_gen/xai` | image backend | xAI `grok-2-image` backend |
| `hermes-achievements` | dashboard tab | Steam-style collectible badges generated from your real Hermes session history |
| `kanban/dashboard` | dashboard tab | Kanban board UI for the multi-agent dispatcher — tasks, comments, fan-out, board switching. See [Kanban Multi-Agent](./kanban.md). |
| `nv-approval-ledger` | standalone (hook + 3 tools) | Immutable fleet approval-decision ledger — writer-gated agent decisions and webhook-observed human PR-review verdicts, read via `list_trusted_decisions` |
| `nv-artifact` | standalone (4 hooks + 2 tools + dashboard tab) | Fleet PR→session ownership index (first-claim-wins) — the worker who creates a PR owns it, later PR webhook events reach the owning session instead of a new orphan — plus per-artifact outcome/cost analytics read via `hermes pr remap` / `hermes outcomes funnel\|winrate\|cost-per-merge` and an **Artifacts** dashboard page |
| `nv-cost-cap` | standalone (6 hooks + llm_execution middleware + CLI) | Two-tier per-session cost cap — accrues per-session spend from Hermes's own accounting (subagent+aux+codex inclusive), Tier-1 p90 escalation / Tier-2 hard ceiling, immortal sessions capped per day, unknown pricing fail-closed; a non-immortal Tier-2 crossing stops that session in-band (never raises) plus an optional profile ESTOP belt; runtime policy via the orchestrator-only `hermes cost-cap` CLI. See [nv-cost-cap](../../developer-guide/plugins/nv-cost-cap.md). |

Memory providers (`plugins/memory/*`) and context engines (`plugins/context_engine/*`) are listed separately on [Memory Providers](./memory-providers.md) — they're managed through `hermes memory` and `hermes plugins` respectively. The full per-plugin detail for the hooks-based plugins follows.

### disk-cleanup

Auto-tracks and removes ephemeral files created during sessions — test scripts, temp outputs, cron logs, stale chrome profiles — without requiring the agent to remember to call a tool.

**How it works:**

| Hook | Behaviour |
|---|---|
| `post_tool_call` | When `write_file` / `terminal` / `patch` creates a file matching `test_*`, `tmp_*`, or `*.test.*` inside `HERMES_HOME` or `/tmp/hermes-*`, track it silently as `test` / `temp` / `cron-output`. | <!-- no-tmp: ok — documents the plugin's scope guard -->
| `on_session_end` | If any test files were auto-tracked during the turn, run the safe `quick` cleanup and log a one-line summary. Stays silent otherwise. |

**Deletion rules:**

| Category | Threshold | Confirmation |
|---|---|---|
| `test` | every session end | Never |
| `temp` | >7 days since tracked | Never |
| `cron-output` | >14 days since tracked | Never |
| empty dirs under HERMES_HOME | always | Never |
| `research` | >30 days, beyond 10 newest | Always (deep only) |
| `chrome-profile` | >14 days since tracked | Always (deep only) |
| files >500 MB | never auto | Always (deep only) |

**Slash command** — `/disk-cleanup` available in both CLI and gateway sessions:

```
/disk-cleanup status                     # breakdown + top-10 largest
/disk-cleanup dry-run                    # preview without deleting
/disk-cleanup quick                      # run safe cleanup now
/disk-cleanup deep                       # quick + list items needing confirmation
/disk-cleanup track <path> <category>    # manual tracking
/disk-cleanup forget <path>              # stop tracking (does not delete)
```

**State** — everything lives at `$HERMES_HOME/disk-cleanup/`:

| File | Contents |
|---|---|
| `tracked.json` | Tracked paths with category, size, and timestamp |
| `tracked.json.bak` | Atomic-write backup of the above |
| `cleanup.log` | Append-only audit trail of every track / skip / reject / delete |

<!-- no-tmp: ok — documents the plugin's scope guard -->
**Safety** — cleanup only ever touches paths under `HERMES_HOME` or `/tmp/hermes-*`. Windows mounts (`/mnt/c/...`) are rejected. Well-known top-level state dirs (`logs/`, `memories/`, `sessions/`, `cron/`, `cache/`, `skills/`, `plugins/`, `disk-cleanup/` itself) are never removed even when empty — a fresh install does not get gutted on first session end. User project trees (`workspace/`, `projects/`, `plans/`, `home/`) are never tracked or swept at all: a `test_*.py` or `tmp_*` file inside your project is source code, not scratch. `kanban/` (task attachments and workspaces) is never tracked either, and a tracked *directory* under a protected top level such as `cache/` is never removed — only the files inside it age out.

**Enabling:** `hermes plugins enable disk-cleanup` (or check the box in `hermes plugins`).

**Disabling again:** `hermes plugins disable disk-cleanup`.

### security-guidance

Fast pattern-matched security warnings on file writes. When the agent's `write_file` / `patch` / `skill_manage` calls carry content matching a known-dangerous code pattern — `pickle.load`, `yaml.load` without `SafeLoader`, `eval(`, `os.system`, `subprocess(...,  shell=True)`, JS `child_process.exec`, React `dangerouslySetInnerHTML`, raw `.innerHTML =` / `.outerHTML =` / `document.write`, Node `crypto.createCipher`, AES ECB mode, TLS verification disabled, XXE-prone `xml.etree` / `minidom` parsers, `<script src="//..." >` without SRI, `torch.load` without `weights_only=True`, GitHub Actions `${{ github.event.* }}` injection — the plugin appends a `⚠️ Security guidance` block to the tool's result.

The file is still written. The model reads the warning in the next turn's tool message and can either fix the code or document why the construct is safe in this context. Pattern matching has a non-trivial false-positive rate, which is why warn (not block) is the default.

**Coverage:** 25 rules total, covering unsafe deserialization, command injection, XSS sinks, crypto footguns, XXE, supply-chain (SRI), and CI/CD workflow injection. The pattern data is a verbatim Apache-2.0 fork of [Anthropic's `claude-plugins-official`](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/security-guidance/hooks) — see the plugin's `LICENSE` and `NOTICE` files for attribution.

**Modes:**

| Env var | Effect |
|---|---|
| (unset) | **warn mode** (default) — file is written, warning appended to result |
| `SECURITY_GUIDANCE_BLOCK=1` | **block mode** — write refused, warning returned as the block reason |
| `SECURITY_GUIDANCE_DISABLE=1` | kill switch — plugin loads but does nothing |

**Enabling:** `hermes plugins enable security-guidance` (or check the box in `hermes plugins`).

**Disabling again:** `hermes plugins disable security-guidance`.

**What it does not do (yet):** the upstream Anthropic plugin has two more layers — an LLM diff review on each agent turn that touched files, and an agentic commit-time review that traces data flow across files. Neither is ported. The agent can already run those reviews on demand via `delegate_task`.

### Langfuse (moved to the plugin catalog)

Langfuse tracing is no longer bundled with Hermes. It ships as the official
[`langfuse`](https://github.com/NousResearch/hermes-official-plugins/tree/main/langfuse) catalog plugin, with the same hooks, `HERMES_LANGFUSE_*`
environment variables and capture modes:

```bash
hermes plugins install langfuse
```

Agents that had `observability/langfuse` enabled get the plugin installed and
enabled automatically by `hermes update` (or on the first start after updating),
and keep tracing to the same Langfuse project. Setup, tuning and capture modes
are documented in the [plugin's README](https://github.com/NousResearch/hermes-official-plugins/tree/main/langfuse).

### Google Meet and Teams meeting pipeline (moved to the plugin catalog)

The Google Meet participant and the Microsoft Teams meeting pipeline are no
longer bundled with Hermes. They ship as the official
[`google-meet`](https://github.com/NousResearch/hermes-official-plugins/tree/main/google-meet)
and [`teams-pipeline`](https://github.com/NousResearch/hermes-official-plugins/tree/main/teams-pipeline)
catalog plugins. Both stay opt-in — install only the one you want:

```bash
hermes plugins install google-meet --enable      # meet_join / meet_status / meet_transcript / meet_leave / meet_say
hermes plugins install teams-pipeline --enable   # Graph-backed Teams meeting summaries
```

Agents that had `google_meet` or `teams_pipeline` enabled get the matching
plugin installed and enabled automatically by `hermes update` (or on the next
agent or gateway start). The old names keep working as aliases in
`plugins.enabled` / `plugins.disabled`. Tool names, the `google_meet` toolset,
the `hermes meet` and `hermes teams-pipeline` commands, the `HERMES_MEET_*` and
`MSGRAPH_*` environment variables, `platforms.teams.extra.meeting_pipeline`
and the stored data (`workspace/meetings/`, `teams_pipeline_store.json`) are
unchanged.

What the `google-meet` plugin sends off the machine: the bot opens the Meet
URL in Playwright's Chromium (Google Meet sees the guest name and the bot's
camera and microphone, which are Chromium's fake devices in transcribe mode);
captions are scraped from the page into a local `transcript.txt` and reach
your model provider only as `meet_transcript` tool output. Realtime mode sends
the `meet_say` text (plus the session instructions and voice) to the OpenAI
Realtime API and plays the returned speech into the call; meeting audio is
never sent to OpenAI. A remote node is reached over a plain WebSocket with a
shared token. The plugin's README has the full list with code references.

Known limitation: Hermes runs `on_session_end` after every agent turn, and the
plugin's hook stops a running bot, so a meeting joined with `meet_join` is left
when that turn ends
([hermes-official-plugins#518](https://github.com/NousResearch/hermes-official-plugins/issues/518)).
Remote nodes run transcribe mode only.

The `hermes-agent[google-meet]` extra is gone: `hermes plugins install
google-meet` installs Playwright and `websockets` itself, and `hermes meet
install` still installs Chromium and the audio tools. The
[Microsoft Graph webhook adapter](../messaging/msgraph-webhook.md) and the
[Teams](../messaging/teams.md) chat platform stay in core; see
[Teams meetings](../messaging/teams-meetings.md) for pipeline setup.

### NeMo Relay native integration (migration note)

NeMo Relay no longer uses a bundled Hermes plugin. Hermes supports it directly, so do not run `hermes plugins enable observability/nemo_relay`.

See the [NeMo Relay guide](../../integrations/nemo-relay.md) for setup, plugin configuration, and trace export.

Configure Relay middleware or exporters through a standard Relay `plugins.toml`. Hermes loads Relay's user configuration (`~/.config/nemo-relay/plugins.toml`) and then its machine-wide system configuration (`/etc/nemo-relay/plugins.toml`, or `%ProgramData%\nemo-relay\plugins.toml` on Windows). Set `HERMES_NEMO_RELAY_PLUGINS_TOML` before starting Hermes only when you want an explicit file to replace the user configuration; the system configuration still has higher precedence. The policy is process-wide for every profile hosted by that Hermes process. Run `hermes doctor` to see which files apply. See the [NeMo Relay observability configuration](https://docs.nvidia.com/nemo/relay/configure-plugins/observability/about) for ATOF, ATIF, and OpenTelemetry options.

The old `HERMES_NEMO_RELAY_ATOF_*` and `HERMES_NEMO_RELAY_ATIF_*` settings no longer configure exporters. When `HERMES_NEMO_RELAY_PLUGINS_TOML` is unset, the gateway warns about remaining legacy variables and `hermes doctor` reports them. Independently discovered Relay user or system exporters still apply.

**Automatic migration.** `hermes update` (and `hermes migrate relay`, or `hermes migrate relay --all-profiles` for every agent home) converts the legacy variables into `<hermes home>/relay-plugins.toml`, sets `HERMES_NEMO_RELAY_PLUGINS_TOML` in that agent's `.env`, and comments the legacy lines out (nothing is deleted). Under a multiplexed gateway every agent home gets its own file. The generated file is validated through Relay before it is written; this is the shape it produces (note the `type = "file"` sink discriminator — a sink without it is rejected):

```toml
version = 1

[[components]]
kind = "observability"
enabled = true

[components.config]
version = 4
enable_full_payloads = false

[components.config.atof]
enabled = true

[[components.config.atof.sinks]]
type = "file"
output_directory = "/home/you/.hermes/telemetry/nemo-relay/atof"
filename = "hermes-atof.jsonl"
mode = "append"

[components.config.atif]
enabled = true
agent_name = "Hermes Agent"
model_name = "unknown"
output_directory = "/home/you/.hermes/telemetry/nemo-relay/atif"
filename_template = "trajectory-{session_id}.json"

[components.config.opentelemetry]
enabled = false
endpoints = []

[components.config.policy]
unknown_component = "warn"
unknown_field = "warn"
unsupported_value = "error"
```

Then add `HERMES_NEMO_RELAY_PLUGINS_TOML=/home/you/.hermes/relay-plugins.toml` to `.env` and restart the gateway.

#### Session-span segmentation (continuous sessions)

Relay exports a span when its scope closes. A continuous gateway session can keep its session span open for days even though each turn span exports normally. Optional segmentation rotates only the session scope at a turn boundary:

```yaml
gateway:
  telemetry:
    session_segments:
      on_compaction: false  # rotate after context compaction
      max_turns: 0          # 0 = unlimited; N = turns per segment
```

| Key | Default | Behavior |
|---|---:|---|
| `on_compaction` | `false` | Rotate after compaction completes, at the next turn boundary. |
| `max_turns` | `0` | Rotate after every N completed turns; `0` disables the cap. |

Both defaults preserve one session scope for the full session. Rotated spans retain the same `session_id` and add `hermes.session.segment` plus `hermes.session.segment_reason` (`compaction` or `max_turns`).

### hermes-achievements

Adds a **Steam-style achievements tab to the dashboard** — 60+ collectible, tiered badges generated from your real Hermes session history. Tool-chain feats, debugging patterns, vibe-coding streaks, skill/memory usage, model/provider variety, lifestyle quirks (weekend and night sessions). Originally authored by [@PCinkusz](https://github.com/PCinkusz) as an external plugin; brought in-tree so it stays in lockstep with Hermes feature changes.

**How it works:**

- Scans your entire `~/.hermes/state.db` session history on the dashboard backend
- Per-session stats are cached by `(started_at, last_active)` fingerprint, so only new or changed sessions re-analyze on subsequent scans
- First-ever scan runs in a background thread — the dashboard never blocks waiting for it, even on databases with thousands of sessions
- Unlock state is persisted to `$HERMES_HOME/plugins/hermes-achievements/state.json`

**Tier progression:** Copper → Silver → Gold → Diamond → Olympian. Each card exposes a "What counts" section listing the exact metric being tracked.

**Achievement states:**

| State | Meaning |
|---|---|
| Unlocked | At least one tier achieved |
| Discovered | Known achievement, progress visible, not yet earned |
| Secret | Hidden until Hermes detects the first related signal in your history |

**API** — routes mount under `/api/plugins/hermes-achievements/`:

| Endpoint | Purpose |
|---|---|
| `GET /achievements` | Full catalog with per-badge unlock state (returns a pending placeholder while the first cold scan is running) |
| `GET /scan-status` | State of the background scanner: `idle` / `running` / `failed`, last duration, run count |
| `GET /recent-unlocks` | Twenty most recently unlocked badges, newest first |
| `GET /sessions/{id}/badges` | Badges earned primarily in one specific session |
| `POST /rescan` | Manual synchronous rescan (blocks; use when the user clicks the rescan button) |
| `POST /reset-state` | Clear unlock history and cached snapshot |

**State files** — live under `$HERMES_HOME/plugins/hermes-achievements/`:

| File | Contents |
|---|---|
| `state.json` | Unlock history: which badges you've earned and when. Stable across Hermes updates. |
| `scan_snapshot.json` | Last completed scan payload (served immediately on dashboard load) |
| `scan_checkpoint.json` | Per-session stats cache keyed by fingerprint (makes warm rescans fast) |

**Performance notes:**

- Cold scan on ~8,000 sessions takes a few minutes. It runs in a background thread on first dashboard request; the UI sees a pending placeholder and polls `/scan-status`.
- **Incremental results during a cold scan** — the scanner publishes a partial snapshot every ~250 sessions so each dashboard refresh shows more badges unlocked as the scan progresses. No minute-long stare at zeros.
- Warm rescan reuses per-session stats for every session whose `started_at` + `last_active` fingerprint matches the checkpoint — completes in seconds even on large histories.
- The in-memory snapshot TTL is 120s; stale requests serve the old snapshot immediately and kick a background refresh. You never wait on a spinner just because TTL expired.

**Enabling:** Nothing to enable — `hermes-achievements` is a dashboard-only plugin (no lifecycle hooks, no model-visible tools). It auto-registers as a tab in `hermes dashboard` on first launch. The `plugins.enabled` config only gates lifecycle/tool plugins; dashboard plugins are discovered purely via their `dashboard/manifest.json`.

**Opting out:** Delete or rename `plugins/hermes-achievements/dashboard/manifest.json`, or override it with a user plugin of the same name in `~/.hermes/plugins/hermes-achievements/` that ships no dashboard. The plugin's state files under `$HERMES_HOME/plugins/hermes-achievements/` survive — reinstalling preserves your unlock history.

### nv-approval-ledger

A single immutable approval-decision ledger for a whole fleet of coworker profiles. It answers one governance question durably: *what did the reviewing agent decide at commit X, and what did the human reviewer decide at commit X?* — so the two can be compared instead of one silently overwriting the other.

**Two write paths, one table.** Rows carry a `provenance` of either `agent_verified` or `human`, and the ledger key is `UNIQUE(repo, pr, commit_sha, provenance)` — an agent decision and a human verdict for the same commit coexist; neither displaces the other.

| Tool / seam | Provenance | Who can call it |
|---|---|---|
| `record_decision` (tool) | `agent_verified` | Only profiles listed in `writers` — enforced in the handler, not just hidden from the schema |
| `record_human_verdict` (internal) | `human` | No one directly — it is in **no** model schema and refuses any call without the in-process door token |
| `pre_gateway_dispatch` (hook) | — | Core, once per inbound; observes the configured `pull_request_review` webhook route and drives the human write through the door |
| `list_trusted_decisions` (tool + in-process API) | — | Read side, gated to `readers` profiles |

**First-write-wins, both paths.** For a fixed `(repo, pr, commit_sha, provenance)` an identical decision is a no-op (`already_recorded`); a conflicting one is refused and logged, never overwritten. Human rows additionally carry the `X-GitHub-Delivery` id under a partial unique index, so replaying a delivery — even with a mutated commit SHA — can never mint a second human row.

**Single fleet ledger.** The SQLite file is pinned to the `ledger_profile` owner's home (`<owner-home>/plugin-data/nv-approval-ledger/data.db`) regardless of which profile or process writes, so every coworker sees one authoritative ledger.

**Trust boundary.** The plugin observes only webhook deliveries that Hermes has already HMAC-validated (`X-Hub-Signature-256`) before building the event — it performs no signature check of its own, and an agent can never forge a `human` row.

**Config** — under `plugins.entries.nv-approval-ledger.settings`:

| Key | Meaning |
|---|---|
| `writers` | Profiles allowed to call `record_decision` (fail-closed: unset ⇒ nobody) |
| `review_route` | The webhook route name whose `pull_request_review` deliveries become `human` rows |
| `ledger_profile` | Owner profile whose home holds the single ledger DB (default `default`) |
| `readers` | Profiles allowed to call `list_trusted_decisions` |

`record_decision` reaches the model only when a profile also enables the `approval_ledger` toolset (`record_human_verdict` is never model-facing); until that toolset is rendered, the ledger still works end-to-end through the webhook door and in-process reads.

**Enabling:** `hermes plugins enable nv-approval-ledger` (or check the box in `hermes plugins`).

**Disabling again:** `hermes plugins disable nv-approval-ledger`.

### nv-artifact

A fleet-wide index that answers *who owns this PR?* durably, so a PR created by one worker stays owned by that worker's session — and so per-artifact outcomes and cost are recorded for the whole fleet. One `plugin_db` holds three tables: the `ownership` and `outcomes` domain tables plus an internal `seen_deliveries` best-effort dedup table.

**Ownership — first-claim-wins.** A `post_tool_call` observer watches every `terminal` and `execute_code` result: a successful invocation whose command carried a `gh pr create` AND whose output contains a `https://github.com/<owner>/<repo>/pull/<n>` URL claims `(repo, pr)` for the calling session. The claim is `INSERT OR IGNORE` on `UNIQUE(repo, pr)`: the first worker wins, a claim from a different profile is refused naming the current holder, and the same holder refreshes its own owning task in place. A command that merely echoes a PR URL (`gh pr view`, `gh pr list`) claims nothing, so an unrelated worker cannot win the irreversible first claim.

**Later events reach the owner, not an orphan.** A single `pre_gateway_dispatch` observer sees every webhook delivery once. For an **unclaimed** `(repo, pr)` it returns `None` and the route's own dispatch is untouched. For a **claimed** `(repo, pr)` it durably enqueues the rendered event as a `notification` on the owning kanban card (resolved `ownership.task_id → tasks.session_id`, the raw owning session id) and returns `{"action":"skip"}`, so the default profile mints no throwaway session; the kanban notifier then wakes the owning (possibly secondary-profile) session by self-posting to that profile's `/p/<profile>/v1/chat/completions` mirror, advancing its cursor only after the turn is confirmed persisted. If the durable enqueue cannot commit the observer still returns `skip` (fail-closed — never `None`), so a claimed PR never re-opens an orphan. Re-delivery of the same `X-GitHub-Delivery` id is de-duplicated (best-effort); the end-to-end delivery guarantee is **at-least-once after the kanban notification commit**, with one documented pre-commit webhook-ingestion residual (because the webhook adapter returns HTTP 202 before the run starts, a gateway crash **or** a failed enqueue between GitHub's 202 and the kanban commit can lose that single delivery, and GitHub does not retry a 202'd delivery).

**Outcomes and cost.** A kanban terminal observer (`kanban_task_completed`) and `on_session_end` append one `outcomes(artifact, terminal_outcome, cost_usd, profile)` row per artifact (`<repo>#<pr>`). `cost_usd` is the sum over all `session_model_usage` rows for the session (actual when recorded, else estimated — so auxiliary/subagent usage is included), attributed to the profile via the ownership row, written as an idempotent `UNIQUE(artifact)` upsert that SETS the recomputed cumulative (repeated `on_session_end` never double-counts, and a later read reflects usage recorded after the first fire).

**Single fleet ledger.** The SQLite file is pinned to the `ledger_profile` owner's home (`<owner-home>/plugin-data/nv-artifact/data.db`) regardless of which profile or process writes, so every coworker resolves one authoritative ledger.

**Reads are orchestrator-only.** `hermes pr remap <repo> <pr> --to <profile> [--task <id>]` re-points ownership; `hermes outcomes funnel|winrate|cost-per-merge` compute the outcome funnel (counts by `terminal_outcome`), win-rate (merged / total artifacts) and cost-per-merge (Σ cost over merged artifacts / merged count). Each verb — and the **Artifacts** dashboard page that renders the same three aggregates — refuses for a non-orchestrator profile. The gate is enforced in the handler (and in the dashboard read), not just by hiding a schema.

**Config** — under `plugins.entries.nv-artifact.settings`:

| Key | Meaning |
|---|---|
| `ledger_profile` | Owner profile whose home holds the single ledger DB (default `default`) |
| `orchestrator_profile` | Profile allowed to run the read verbs and view the dashboard page (default `orchestrator`) |
| `notify_route` | The webhook route the delivery observer matches (default `gh-pr`) |
| `board` | Optional kanban board slug for the owning cards |

`report_pr_created` and `resolve_pr_owner` are never model-facing (claiming is observer-driven). Delivery to a secondary profile's session needs no extra grant: it rides the kanban notifier's durable wake and the api_server's profile-scoped mirror, not a plugin-side message injection.

**Enabling:** `hermes plugins enable nv-artifact` (or check the box in `hermes plugins`).

**Disabling again:** `hermes plugins disable nv-artifact`.

## Adding a bundled plugin

Bundled plugins are written exactly like any other Hermes plugin — see [Build a Hermes Plugin](../../developer-guide/plugins/index.md). The only differences are:

- Directory lives at `<repo>/plugins/<name>/` instead of `~/.hermes/plugins/<name>/`
- Manifest source is reported as `bundled` in `hermes plugins list`
- User plugins with the same name override the bundled version

A plugin is a good candidate for bundling when:

- It has no optional dependencies (or they are already in the declared `all` extra)
- The behaviour benefits most users and is opt-out rather than opt-in
- The logic ties into lifecycle hooks that the agent would otherwise have to remember to invoke
- It complements a core capability without expanding the model-visible tool surface

Counter-examples — things that should stay as user-installable plugins, not bundled: third-party integrations with API keys, niche workflows, large dependency trees, anything that would meaningfully change agent behaviour by default.
