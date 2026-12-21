# health: allow FILE_LINES -- the renderer is loaded standalone by file path (tests, the openshell installer's compose run), so its helpers cannot live in sibling modules it imports relatively
"""Offline renderer for nv-coworker-compose.

Resolves a ``coworker-types.yaml`` lego spec (identity leaf-wins;
invariants/context/skills/workflows/overlays append+dedup; trait-domain
bindings to config) and writes, per coworker type, a complete Hermes profile
distribution SOURCE tree. Pure, offline file output.

Spec-controlled names and source paths are constrained to safe relative
components under the spec directory, so a hostile spec cannot read or overwrite
files outside its own tree.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import shlex
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from hermes_cli.profiles import normalize_profile_name, validate_profile_name
from hermes_constants import get_default_hermes_root, get_hermes_home


def _load_yaml_compat():
    # By path, not a relative import: this module is also loaded standalone by file path.
    import importlib.util
    path = Path(__file__).resolve().parent / "_yaml_compat.py"
    spec = importlib.util.spec_from_file_location("_nv_yaml_compat_compose", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


yaml = _load_yaml_compat()
_logger = logging.getLogger(__name__)

# Spec-controlled names become directory/file components and profile names.
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

# Traits are a small, closed domain — an unknown trait is a spec error, never a
# silently-dropped (inert) config key. The dotted target must be a key a reader
# actually consults: the command allowlist is read TOP-LEVEL via
# config.get("command_allowlist") (approval.py:3188), so a nested
# agent.command_allowlist would be inert. Extend this map only when a new trait
# domain is genuinely wired to a config reader.
_TRAIT_DOMAIN: dict[str, str] = {
    "command_allowlist": "command_allowlist",
}

# This plugin's own key. The render enables it fleet-wide on the coworker
# profiles so its orchestrator-gated onboard tools LOAD everywhere; check_fn then
# keeps them usable only on the orchestrator profile.
_SELF_PLUGIN = "nv-coworker-compose"


def _load_trust():
    # By path, not a relative import: this module is also loaded standalone by file path.
    import importlib.util
    path = Path(__file__).resolve().parent / "openshell" / "trust.py"
    spec = importlib.util.spec_from_file_location("_osh_trust_compose", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_trust = _load_trust()

# Transcript-retention keys enforced as fleet invariants on every rendered
# profile (the DEFAULT multiplexer and every coworker), written whether the input
# spec omits them or declares a different value. Pinned explicitly so a re-pin to
# a tree whose sessions.auto_prune default has flipped to True cannot silently
# start deleting on-disk transcripts + request_dump_* files. Every key has a real
# reader at the pin (see the MEM-F44 fleet-transcript-retention runbook).
_RETENTION_INVARIANTS: dict[str, Any] = {
    "sessions.auto_prune": False,
    "sessions.auto_archive": True,
    "compression.in_place": True,
    "checkpoints.auto_prune": False,
}

# Opt-in maximum-age retention (fleet spec `retention:`). Absent, the
# invariants above stand unchanged (sessions.auto_prune False). Declared, every rendered profile gets the
# session-history window EXPLICITLY (sessions.retention_days, read by the CLI/gateway auto-maintenance:
# cli.py _run_state_db_auto_maintenance, gateway/run.py) and the kanban done-subscription GC capped at the
# same window (kanban.done_sub_retention_days, gateway/kanban_watchers.py; 0 would disable it, so it is never
# 0). Deletion is a separate switch, `enforce`, default false: until an operator turns it on after reading a
# dry-run report, sessions.auto_prune stays False and nothing is deleted.
_RETENTION_SPEC_KEYS = {"max_age_days", "enforce"}
_RETENTION_MAX_DAYS = 365
_RETENTION_PRUNE_INTERVAL_HOURS = 24
_KANBAN_DONE_SUB_DEFAULT_DAYS = 30   # hermes_cli/config_defaults.py kanban.done_sub_retention_days

# Opt-in internal-only data boundary (fleet spec `internal_only:`: a session sees only
# internal or only external untrusted data). Absent, nothing changes. Declared, every rendered
# profile and the DEFAULT get, by configuration:
#  - agent.disabled_toolsets: the listed toolsets first, then any a type already disabled. Hermes subtracts this
#    list on every platform after every other toolset rule (hermes_cli/tools_config.py _get_platform_tools), and the
#    gateway, cron and delegation pass it to the agent as well;
#  - auxiliary.allowed_providers: auxiliary model calls (titles, compression, image description) only on the listed
#    providers, every fallback layer filtered (agent/auxiliary_client.py). Each listed provider must be the profile's
#    model provider or one of its providers: entries, the model provider must be listed (every auxiliary call,
#    compression included, rides it), and no auxiliary task may be pinned elsewhere (the client would refuse it).
_INTERNAL_ONLY_SPEC_KEYS = {"disabled_toolsets", "auxiliary_providers"}
_INTERNAL_ONLY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

# Raised fleet baseline for per-agent curated memory. Stock is 2200/1375
# (config_defaults.py memory.memory_char_limit / memory.user_char_limit) — too
# small for the coworker types — so the render floors every profile up to these.
# A type that legitimately needs more may declare a higher value: it is preserved
# unchanged and per-key (never clamped down, never coupled). Both keys have real
# readers (MemoryStore.__init__ and the _char_limit truncation gate).
_MEMORY_FLOOR: dict[str, int] = {
    "memory.memory_char_limit": 4000,
    "memory.user_char_limit": 2000,
}
# Coworkers and the DEFAULT multiplexer are unattended, so a memory write must
# not stall on a human approval prompt: write_approval is forced off on every
# rendered profile, overriding a spine/type that declared it true.
_MEMORY_INVARIANTS: dict[str, Any] = {"memory.write_approval": False}

# Curator SAFETY invariants (MEM-F42). The curator maintains the agent-created
# skills index that is loaded into every turn's system prompt, so enabling it and
# its rollback-able pre-run backup on every profile is the skills-index leg of
# bounded always-loaded memory. Forced true (never setdefault) so a re-pin to a
# tree whose curator default flipped off cannot silently leave a profile's skills
# index unbounded, and so every real pass attempts a recoverable snapshot. The
# per-role TUNING keys (interval_hours/min_idle_hours/consolidate/prune_builtins)
# are deliberately NOT here — they flow from the resolved spec per profile.
_CURATOR_INVARIANTS: dict[str, Any] = {
    "curator.enabled": True,
    "curator.backup.enabled": True,
}
# backup.keep is a FLOOR, not a fixed value: a spine that legitimately retains a
# deeper snapshot history is preserved (a fixed 5 would delete older snapshots —
# data loss), while a below-floor/0/absent keep is raised to 5 so retention depth
# is a deliberate, visible fleet floor rather than the runtime's implicit 0->1
# clamp. Same floor-MAX shape as _MEMORY_FLOOR.
_CURATOR_BACKUP_KEEP_FLOOR = 5

# Fleet-uniform approval policy (GOV-F23). These eight keys are pinned ONCE,
# machine-wide, in the managed-scope fragment (out_root/managed/config.yaml) that
# native _load_config_impl deep-merges (managed-wins) onto every profile
# (hermes_cli/managed_scope.py:137-176), and are STRIPPED from every per-profile
# config so the immutability split is disjoint — fleet policy is root-owned (a
# /approvals mode change refuses under managed policy, hermes_cli/approval_mode.py:63)
# while the per-role command_allowlist and the render-enforced approvals.deny floor
# stay in the profile config. Every value equals the stock default (the six
# approvals.* at hermes_cli/config_defaults.py:2558-2576, the two security.approval.*
# at :2671-2674), so if the fragment is not yet installed the fleet is no more
# permissive: stock Hermes already denies RECOGNIZED unattended dangerous commands
# (deny-if-detected) and fails the transport closed — fragment-absence safety only,
# NOT a claim every dangerous spelling is blocked (AC-7 is unchanged either way).
# Pinned EXPLICITLY (the MEM-F44 "never by assumption" standard) so a re-pin or an
# upstream default flip cannot silently loosen them. Every key has a real reader
# (readers cited in the GOV-F23 runbook).
_GOV_APPROVALS_MANAGED: dict[str, Any] = {
    "approvals.mode": "smart",
    "approvals.timeout": 300,
    "approvals.cron_mode": "deny",
    "approvals.single_query_mode": "deny",
    "approvals.unattended_mode": "deny",
    "approvals.denial_breaker_threshold": 3,
    # Presentation-path fail-closed hardening. NOT part of the unattended fail-safe:
    # the transport is read only on the human-approval / gateway path
    # (approval.py:4303-4316, from :5138/:5631, both AFTER the non-interactive
    # block), never on the unattended deny path. Pinning them denies flipping
    # transport_fallback to "builtin" (which would re-route a failed plugin
    # transport to a built-in surface instead of denying), so the human-approval
    # path stays fail-closed.
    "security.approval.transport": "builtin",
    "security.approval.transport_fallback": "deny",
}

# Two safety pins, written into the same managed fragment, so managed-wins makes them
# hold on every profile. Both only tighten.
#  - security.allow_lazy_installs: false. Since v0.23.2 the default-plugin pass
#    installs the catalog's `default: true` plugins (read from the live upstream
#    catalog) into every profile, and pm installs on demand. Nothing is fetched while
#    this is off (hermes_cli/default_plugins.py fetch_policy, pm/install.py
#    lazy_installs_allowed).
#  - delegation.max_iterations: 250. The step cap of every subagent
#    (agent/subagents/spawn.py takes only the config value, never a caller's).
#    Hermes' default is 250 now; upstream v1.0.0 removes it. A profile that declares
#    a lower cap is refused (_refuse_raised_delegation_cap): the managed 250 would
#    raise it.
#  - dashboard.sessions: legacy. Desktop chats stay in the serve process. Upstream
#    v1.0.0 adds the key (unset = gateway): serve would relay every Desktop socket to
#    the profile's gateway and start an on-demand `gateway run --sessions-only` when
#    none answers (hermes_cli/web_server_session_relay.py). No reader before v1.0.0.
#  - plugins.auto_update_check_hours: 0 and plugins.auto_apply: false. Since v1.0.4
#    Hermes checks every git-installed plugin for updates once a day (unset = 24) and
#    applies what it finds (unset = on) (hermes_cli/plugins_cadence.py). The fleet's
#    plugins are sha-pinned installs: no unattended check, nothing applied. No reader
#    before v1.0.4.
_SAFETY_PINS_MANAGED: dict[str, Any] = {
    "security.allow_lazy_installs": False,
    "delegation.max_iterations": 250,
    "dashboard.sessions": "legacy",
    "plugins.auto_update_check_hours": 0,
    "plugins.auto_apply": False,
}

# Reserved sibling directory under out_root for the managed fragment. A coworker
# type named 'managed' is rejected so its profile dir cannot collide with it.
_MANAGED_FRAGMENT_DIR = "managed"

# Force-push / tag / release deny floor (GOV-F23). These verbs must never run
# unattended, so the render ENFORCES this floor by OVERWRITING approvals.deny on
# EVERY rendered profile (per-role, DEFAULT and orchestrator) with exactly this
# fixed 46-glob list — whatever the coworker type or spine declared. Enforcing
# (not passing through) makes the floor a render-GUARANTEED fleet-safety property:
# a spec that declares a weak or absent deny still ships the full floor.
# approvals.deny is the one guard layer that fires PRE-detection and even under
# --yolo (tools/approval.py:4772, BEFORE the yolo / mode=off bypass at :4781), so a
# profile with no floor has no force-push backstop at all.
#
# approvals.deny rules are matched with fnmatch.fnmatchcase against the WHOLE
# normalized command (tools/approval.py:818-822), anchored whole-string with
# leading/trailing '*', and are ORDER-TOLERANT: they match --force / -f / +refspec
# in ANY argument order. This is a best-effort in-surface backstop for the common,
# combined-flag and global-option force-push/tag/release spellings — NOT an
# exhaustive detector. It complements the core dangerous-command detector
# (tools/approval.py:1227-1228), which covers only --forc*/-f and MISSES +refspec
# and combined -f clusters and has NO tag/release rule at all; a shell-wrapped or
# chained spelling still slips this anchored block-list — the fail-open class is
# recorded honestly by AC-7 and owned by GOV-ENF, NOT closed here.
#
# fnmatch has NO word boundary, so each force short-flag cluster uses the [!- ]
# (not-dash, not-space) class to keep the force 'f' inside a single-dash short
# cluster so '*' cannot cross a space into a branch name: a naive 'git *push* -*f*'
# would over-block a normal 'git push -u origin fix' (the '*' crosses ' -u' into the
# 'f' of 'fix'). One [!- ] per flag letter before 'f' covers 'f'
# at cluster positions 1-3 (-f, -uf, -uqf). The 'git push* *+*' / 'git -*push* *+*'
# pair catches the unquoted and shell-quoted +refspec, contiguous and behind a git
# global option.
#
# Release tags: the ONE tag push the floor lets through is a create of a single
# Slang release tag from an explicit source,
#   git push <remote> <commit>:refs/tags/vYYYY.N[.N]
# i.e. a name that fully matches v20[2-9][0-9]\.(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2}))?
# (the floor checks the NAME, any commit-ish source).
# `git tag` stays denied, so there is no local tag to move; --force / +refspec stay
# denied, so there is no overwrite. On top: push deletes (--delete and abbreviations
# from --del; -d and an empty-source `:ref` refspec of a tag), bulk pushes that carry or prune
# tags (--tags, --follow-tags, --mirror, --prune and their unambiguous abbreviations;
# push.followTags / remote.*.mirror by config), and every `refs/tags/<name>` refspec
# side (after ':', a space or a quote) whose name is NOT a release name: the 21 name
# globs are the complement of that regex, proven over every short name shape by
# test_nv_coworker_compose_tag_floor.py. Option globs need a space before the option and skip the
# abbreviations that collide with common gh/glab flags (--de: --description, --ta:
# --target-branch, --mi: --milestone), since a chained `git push ... && glab ...` is
# matched as one string. Residuals (best-effort, like the force globs): those short
# abbreviations, a -d cluster or -d / `:name` of a bare non-release tag name,
# `git push <remote> tag <name>` and a bare tag name (a tag fetched from elsewhere),
# a remote.*.push refspec set earlier,
# aliases; and matching is case-folded, so `V2026.1` passes here. A deployment that
# must close these checks the push itself on the wire and protects the tags on the
# server (a protected tag refuses a move or a push-delete). WHO may create a tag and
# WHERE is that deployment's rule, not this floor's: this floor is uniform for every
# role.
_GOV_APPROVALS_DENY_FLOOR: list[str] = [
    "git *push* --forc*",       # --force / --force-with-lease, any argument order
    "git *push* -f",            # standalone -f at command end
    "git *push* -f *",          # standalone -f mid-command
    "git *push* -f[!- ]*",      # force cluster, f-first (-fu, -fq, -fuq…)
    "git *push* -[!- ]f*",      # force cluster, f-second (-uf, -qf, -ufq…)
    "git *push* -[!- ][!- ]f*", # force cluster, f-third (-uqf)
    "git push* *+*",            # +refspec force-push, unquoted or shell-quoted
    "git -*push* *+*",          # +refspec force-push behind a git global option
    "git tag *",                # tag create / delete / move
    "git -* tag *",             # tag verb behind a git global option
    "gh release *",             # gh release create / delete / edit
    "gh -* release *",          # gh release verb behind a gh global option
    "git *push* --del*",        # push delete: --delete and its abbreviations --del, --dele, ...
    "git *push* -d *refs/tags/*",               # -d of a tag (scoped to tags: `-d` is also
    "git *push* -d *v20[2-9][0-9].*",           # gh/glab's --draft / --description)
    "git *push* *[ '\"]:refs/tags/*",            # empty-source refspec (:ref) = delete of a
    "git *push* *[ '\"]:v20[2-9][0-9].*",        # tag (scoped: ` :` also appears in prose)
    "git *push* --tag",         # --tags / --tag: every local tag in one push (at command end)
    "git *push* --tag[s =]*",   # ... mid-command (not --target-*, not --tag-name)
    "git *push* --fol*",        # --follow-tags and abbreviations: annotated tags ride along with a branch
    "git *push* --mir*",        # --mirror and abbreviations: every ref, forced, with deletes (not --milestone)
    "git *push* --pru*",        # --prune and abbreviations: deletes remote refs
    "git *push.followtags*",    # follow-tags or mirror turned on by config (matching is case-folded)
    "git *remote.*.mirror*",
    "git remote *--mirror*",
    "git *push *[: '\"]refs/tags/",                   # refs/tags/<name> with a name that is
    "git *push *[: '\"]refs/tags/v",                  # not a release name (vYYYY.N[.N]): the
    "git *push *[: '\"]refs/tags/v2",                 # complement of the release regex
    "git *push *[: '\"]refs/tags/v20",
    "git *push *[: '\"]refs/tags/v20[2-9]",
    "git *push *[: '\"]refs/tags/[!v]*",
    "git *push *[: '\"]refs/tags/v[!2]*",
    "git *push *[: '\"]refs/tags/v2[!0]*",
    "git *push *[: '\"]refs/tags/v20[!2-9]*",
    "git *push *[: '\"]refs/tags/v20[2-9][!0-9]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9][!.]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9]",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].[!0-9]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].0[0-9]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].[0-9][0-9][0-9][0-9]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].*[!0-9.]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].*.",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].*.*.*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].*.0[0-9]*",
    "git *push *[: '\"]refs/tags/v20[2-9][0-9].*.[0-9][0-9][0-9][0-9]*",
]

# Engage-mode → per-platform gate keys (RT-F02). ``config.engage`` is the plugin's
# OWN spec vocabulary — a pseudo-key with no core reader — so _render_engage
# translates it into the concrete keys each platform adapter reads under
# ``platforms.<p>.extra`` and removes it. This table is fail-closed: a
# (platform, mode) pair absent here raises CompositionError rather than rendering
# an unrecognised or unrestricting gate. The key sets DIVERGE per platform because
# the adapters diverge — Slack carries the full strict/thread/pattern set; Discord
# has no strict_mention/mention_patterns resolver (so ``pattern`` is unsupported);
# Telegram is chat-scoped (free_response_chats/allowed_chats) with no strict/thread
# sticky model (so ``mention-sticky`` is unsupported). ``mention`` keeps sticky OFF
# (strict + thread both true); ``mention-sticky`` turns it ON (both false), which is
# what enables Slack's _register_mentioned_thread wake.
_ALL_ENGAGE_MODES = ("mention", "mention-sticky", "pattern", "always-on")

_ENGAGE_CAPS: dict[str, dict[str, Any]] = {
    "slack": {
        "scope_key": "allowed_channels",
        "free_response_key": "free_response_channels",
        # keys that override the scope allowlist (not mode keys): neutralized only
        # when sender_scope is declared, so a declared scope stays authoritative.
        # reaction_trigger_target rewrites a reaction turn's channel and can route a
        # reaction from outside the scope into an allowlisted target (adapter.py:5703).
        "scope_bypass": {"reaction_trigger_target": ""},
        "modes": {
            "mention": {"require_mention": True, "strict_mention": True,
                        "thread_require_mention": True, "mention_patterns": [],
                        "free_response_channels": [], "require_mention_channels": []},
            "mention-sticky": {"require_mention": True, "strict_mention": False,
                               "thread_require_mention": False, "mention_patterns": [],
                               "free_response_channels": [], "require_mention_channels": []},
            "pattern": {"require_mention": True, "strict_mention": True,
                        "thread_require_mention": True, "mention_patterns": [],
                        "free_response_channels": [], "require_mention_channels": []},
            "always-on": {"require_mention": True, "strict_mention": False,
                          "thread_require_mention": False, "mention_patterns": [],
                          "free_response_channels": [], "require_mention_channels": []},
        },
    },
    "discord": {
        "scope_key": "allowed_channels",
        "free_response_key": "free_response_channels",
        "scope_bypass": {},  # no config-key allowlist bypass exists (voice-linked free-response is runtime state)
        "modes": {
            "mention": {"require_mention": True, "thread_require_mention": True,
                        "free_response_channels": []},
            "mention-sticky": {"require_mention": True, "thread_require_mention": False,
                               "free_response_channels": []},
            "always-on": {"require_mention": True, "thread_require_mention": False,
                          "free_response_channels": []},
        },
    },
    "telegram": {
        "scope_key": "allowed_chats",
        "free_response_key": "free_response_chats",
        # guest_mode:true admits an @mention from a chat OUTSIDE allowed_chats
        # (adapter.py:9853-9855), so it bypasses a declared sender_scope.
        "scope_bypass": {"guest_mode": False},
        # free_response_topics is the topic-granularity twin of free_response_chats:
        # both admit an unmentioned message before the require_mention gate
        # (adapter.py:9861 before :9863), so it is a mode key reset in every mode.
        "modes": {
            "mention": {"require_mention": True, "mention_patterns": [],
                        "free_response_chats": [], "free_response_topics": [],
                        "observe_unmentioned_group_messages": False},
            "pattern": {"require_mention": True, "mention_patterns": [],
                        "free_response_chats": [], "free_response_topics": [],
                        "observe_unmentioned_group_messages": False},
            "always-on": {"require_mention": True, "mention_patterns": [],
                          "free_response_chats": [], "free_response_topics": [],
                          "observe_unmentioned_group_messages": False},
        },
    },
}

# Fleet session-mode policy (RT-F03). A session mode is a FLEET-WIDE property:
# under gateway.multiplex_profiles the gateway builds ONE SessionStore from the
# single DEFAULT-profile config (gateway/run.py:7474) and hands that same store
# to every profile's adapter (gateway/run.py:16823), so the isolation flags are
# gateway-global, never per-profile. The two flags below are the store-lane keys
# SessionStore reads (gateway/config.py:1220-1221 -> gateway/session.py:2010-2017).
_SESSION_FLAG_KEYS: tuple[str, str] = ("group_sessions_per_user", "thread_sessions_per_user")

# Accepted session modes -> the (group, thread) sessions-per-user flags each
# renders. per-thread is the native default (group split per user, thread shared).
_SESSION_MODE_FLAGS: dict[str, dict[str, bool]] = {
    "shared": {"group_sessions_per_user": False, "thread_sessions_per_user": False},
    "per-thread": {"group_sessions_per_user": True, "thread_sessions_per_user": False},
}
_DEFAULT_SESSION_MODE = "per-thread"

# agent-shared is the always-on native Bot Chat lane (one conversation per
# coworker, resolved by exact title, hermes_state.py:10061-10066), NOT a
# session-isolation flag mode; declaring it as a session_mode is rejected so a
# spec cannot silently encode it as flags.
_AGENT_SHARED_MODE = "agent-shared"

# distribution.yaml distribution_owned: the stock DEFAULT_DIST_OWNED
# (hermes_cli/profile_distribution.py:88-95) plus the extras this render adds.
# "scripts" carries the rendered webhook route scripts to $HERMES_HOME/scripts/ on
# install (webhook_filters resolves scripts there) for the DEFAULT profile and for
# each profile a CI-gated route binds; the installer skips a declared owned path
# that a profile does not have, so coworker profiles without a scripts/ dir are
# unaffected (hermes_cli/profile_distribution.py:372-374).
_DIST_OWNED: list[str] = [
    "SOUL.md", "config.yaml", "mcp.json", "skills", "cron",
    "distribution.yaml", "skill-bundles", ".env.template", "scripts",
]

# LOOP-F40 CI-gate route scripts materialized into the DEFAULT profile's
# scripts/ dir; a route's `script:` in the fleet spec references them by name.
_ROUTE_SCRIPTS = ("pr_ci_gate.py", "check_gate.py")

_ENV_TEMPLATE_BODY = (
    "# Environment variables for this Hermes coworker distribution.\n"
    "# The installer renames this file to .env.EXAMPLE; copy it to .env and\n"
    "# fill in real values before running.\n"
    "\n"
    "# Fleet raw-request capture is OFF by default: a dump holds the preflight\n"
    "# request payload (conversation content, secret-redacted) beside each session\n"
    "# file. Turn it on only to debug, where that is allowed: run `hermes onboard\n"
    "# coworker ... --capture-requests` (it then sets it in each installed profile's\n"
    "# active .env), or see the fleet raw-request-capture runbook\n"
    "# (website/docs/user-guide/fleet-raw-request-capture.md) for the gateway\n"
    "# process. Terminal API-error response bodies are dumped regardless.\n"
    "HERMES_DUMP_REQUESTS=false\n"
)

# Source workflow bodies carry this marker where render-time overlay bodies land.
_OVERLAY_SPLICE_MARKER = "OVERLAY-SPLICE-POINT"


class CompositionError(Exception):
    """Raised when a coworker-types.yaml spec cannot be composed."""


def _safe_name(kind: str, name: Any) -> str:
    """A spec name safe to use as a path component and a profile name."""
    if not isinstance(name, str) or not _SAFE_NAME_RE.match(name):
        raise CompositionError(f"unsafe {kind} name: {name!r}")
    return name


def _safe_join(root: Path, *parts: str) -> Path:
    """Resolve ``parts`` beneath ``root``, rejecting absolute paths and ``..``
    escapes so a spec cannot reach outside its own tree."""
    resolved_root = root.resolve()
    target = resolved_root.joinpath(*parts).resolve()
    if target != resolved_root and resolved_root not in target.parents:
        raise CompositionError(f"path escapes {resolved_root}: {parts!r}")
    return target


def load_spec(spec: str) -> dict[str, Any]:
    """Parse a coworker-types.yaml spec file into a plain dict."""
    return yaml.safe_load(Path(spec).read_text(encoding="utf-8-sig")) or {}


def _dedup(items: list[Any]) -> list[Any]:
    seen = set()
    out = []
    for it in items:
        key = json.dumps(it, sort_keys=True) if isinstance(it, (dict, list)) else it
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def _deep_merge(base: Any, overlay: Any) -> Any:
    """Recursively merge ``overlay`` onto ``base``; leaf (overlay) wins.

    Dicts merge key-wise; every other type (including lists) is replaced by the
    overlay value — the leaf-wins semantics the extends chain needs for
    identity, traits and config scalars/lists.
    """
    if isinstance(base, dict) and isinstance(overlay, dict):
        out = dict(base)
        for k, v in overlay.items():
            out[k] = _deep_merge(out[k], v) if k in out else copy.deepcopy(v)
        return out
    return copy.deepcopy(overlay)


def _set_dotted(mapping: dict[str, Any], dotted: str, value: Any) -> None:
    node = mapping
    parts = dotted.split(".")
    for key in parts[:-1]:
        nxt = node.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            node[key] = nxt
        node = nxt
    node[parts[-1]] = copy.deepcopy(value)


def _get_dotted(mapping: dict[str, Any], dotted: str) -> Any:
    """Read counterpart to ``_set_dotted``: return the leaf named by a dotted
    path, or ``None`` if any segment is absent or blocked by a non-mapping node.
    Used to compare a declared value against the floor before enforcing it."""
    node: Any = mapping
    for key in dotted.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _pop_dotted(mapping: dict[str, Any], dotted: str) -> None:
    """Remove the leaf named by a dotted path, then prune each now-empty mapping
    along the path bottom-up. A sibling key that is still populated stops the
    prune, so an unrelated ``security.*`` value survives while ``security.approval``
    is emptied. A path that is absent or blocked by a non-mapping node is a no-op."""
    parts = dotted.split(".")
    chain: list[tuple[dict[str, Any], str]] = []
    node: Any = mapping
    for key in parts[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            return
        chain.append((node, key))
        node = child
    leaf = parts[-1]
    if leaf not in node:
        return
    node.pop(leaf)
    for container, key in reversed(chain):
        branch = container.get(key)
        if isinstance(branch, dict) and not branch:
            container.pop(key, None)
        else:
            break


def _ensure_list_member(config: dict[str, Any], dotted: str, value: str) -> None:
    """Append ``value`` to the list at ``dotted`` iff absent, preserving every
    pre-existing entry — the opposite of ``_set_dotted``'s overwrite. A missing
    or non-list leaf is replaced with a fresh single-element list."""
    current = _get_dotted(config, dotted)
    items = list(current) if isinstance(current, list) else []
    if value not in items:
        items.append(value)
    _set_dotted(config, dotted, items)


def _is_platform_key(key: Any) -> bool:
    """True iff ``key`` names a platform (including dynamically-registered plugin
    platforms), tested with the ``Platform(key)`` constructor rather than by
    iterating the enum."""
    if not isinstance(key, str):
        return False
    from gateway.config import Platform

    try:
        Platform(key)
        return True
    except ValueError:
        return False


def _resolve_retention_policy(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The fleet spec's optional ``retention:`` block, validated (fail closed) BEFORE any profile is written.

    ``retention: {max_age_days: <1..365>, enforce: <bool, default false>}``. Absent -> None (no change to
    any render). Anything else -> CompositionError."""
    raw = data.get("retention")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise CompositionError(f"retention must be a mapping, got {type(raw).__name__}")
    unknown = sorted(set(raw) - _RETENTION_SPEC_KEYS)
    if unknown:
        raise CompositionError(f"retention: unknown key(s) {unknown}; allowed: {sorted(_RETENTION_SPEC_KEYS)}")
    days = raw.get("max_age_days")
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= _RETENTION_MAX_DAYS:
        raise CompositionError(f"retention.max_age_days must be an integer 1..{_RETENTION_MAX_DAYS}, got {days!r}")
    enforce = raw.get("enforce", False)
    if not isinstance(enforce, bool):
        raise CompositionError(f"retention.enforce must be true or false, got {enforce!r}")
    return {"max_age_days": days, "enforce": enforce}


def _enforce_retention(config: dict[str, Any], policy: Optional[dict[str, Any]] = None) -> None:
    """Force the fleet-safe retention values onto ``config``, overriding a
    declared value and inserting an omitted one alike — the requirement's
    "explicitly and never by assumption". A setdefault-style fill would leave a
    stale unsafe value untouched, so this always overwrites the leaf.

    With a ``retention:`` policy (``_resolve_retention_policy``) the session window is written explicitly and
    ``sessions.auto_prune`` follows ``enforce`` (False = dry run: nothing deleted). The kanban done-subscription
    GC keeps a declared shorter window but never exceeds the policy and is never disabled (<= 0)."""
    for dotted, value in _RETENTION_INVARIANTS.items():
        _set_dotted(config, dotted, value)
    if policy is None:
        return
    days = policy["max_age_days"]
    _set_dotted(config, "sessions.auto_prune", policy["enforce"])
    _set_dotted(config, "sessions.retention_days", days)
    _set_dotted(config, "sessions.min_interval_hours", _RETENTION_PRUNE_INTERVAL_HOURS)
    declared = _get_dotted(config, "kanban.done_sub_retention_days")
    if isinstance(declared, bool) or not isinstance(declared, int) or declared <= 0:
        declared = _KANBAN_DONE_SUB_DEFAULT_DAYS
    _set_dotted(config, "kanban.done_sub_retention_days", min(declared, days))


def _internal_only_names(value: Any, key: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise CompositionError(f"internal_only.{key} must be a non-empty list, got {value!r}")
    names = []
    for item in value:
        if not isinstance(item, str) or not _INTERNAL_ONLY_NAME_RE.match(item):
            raise CompositionError(f"internal_only.{key}: {item!r} is not a lower-case name")
        if item in names:
            raise CompositionError(f"internal_only.{key}: {item!r} is listed twice")
        names.append(item)
    return names


def _resolve_internal_only_policy(data: dict[str, Any]) -> Optional[dict[str, list[str]]]:
    """The fleet spec's optional ``internal_only:`` block, validated (fail closed) BEFORE any profile is written.

    ``internal_only: {disabled_toolsets: [<toolset>, ...], auxiliary_providers: [<provider>, ...]}`` (either key
    may be omitted, not both). Absent -> None (no change to any render). Anything else -> CompositionError."""
    raw = data.get("internal_only")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise CompositionError(f"internal_only must be a non-empty mapping, got {raw!r}")
    unknown = sorted(set(raw) - _INTERNAL_ONLY_SPEC_KEYS)
    if unknown:
        raise CompositionError(
            f"internal_only: unknown key(s) {unknown}; allowed: {sorted(_INTERNAL_ONLY_SPEC_KEYS)}")
    policy: dict[str, list[str]] = {}
    if "disabled_toolsets" in raw:
        from tools.toolsets import TOOLSETS

        names = _internal_only_names(raw["disabled_toolsets"], "disabled_toolsets")
        for name in names:
            ts = TOOLSETS.get(name)
            # A platform bundle (hermes-*) or a posture toolset only subtracts its non-core delta
            # (model_tools.py), so it would not mean "this capability is off".
            if not isinstance(ts, dict) or name.startswith("hermes-") or ts.get("posture"):
                raise CompositionError(
                    f"internal_only.disabled_toolsets: {name!r} is not a capability toolset (toolsets.py)")
        policy["disabled_toolsets"] = names
    if "auxiliary_providers" in raw:
        names = _internal_only_names(raw["auxiliary_providers"], "auxiliary_providers")
        vague = [n for n in names if n in ("auto", "main", "custom")]
        if vague:
            raise CompositionError(
                f"internal_only.auxiliary_providers: {vague} do not name one provider; list providers: entries")
        policy["auxiliary_providers"] = names
    return policy


def _enforce_internal_only(config: dict[str, Any], policy: Optional[dict[str, list[str]]],
                           profile_name: str) -> None:
    """Write the ``internal_only:`` policy into one rendered profile (see _INTERNAL_ONLY_SPEC_KEYS). Runs after
    the model-provider render, so the provider checks see the final ``model``/``providers`` blocks."""
    if policy is None:
        return
    toolsets = policy.get("disabled_toolsets")
    if toolsets:
        from agent.skill_utils import parse_config_string_list

        declared = [n.strip() for n in parse_config_string_list(_get_dotted(config, "agent.disabled_toolsets"))
                    if n.strip()]
        _set_dotted(config, "agent.disabled_toolsets", list(toolsets) + [n for n in declared if n not in toolsets])
    providers = policy.get("auxiliary_providers")
    if not providers:
        return
    main = str(_get_dotted(config, "model.provider") or "").strip().lower()
    if main.startswith("custom:"):
        main = main.split(":", 1)[1].strip()
    named = config.get("providers")
    named = {str(k).strip().lower() for k in named} if isinstance(named, dict) else set()
    unknown = [p for p in providers if p != main and p not in named]
    if unknown:
        raise CompositionError(
            f"coworker {profile_name!r}: internal_only.auxiliary_providers {unknown} is neither the model provider "
            f"({main or 'unset'}) nor a providers: entry {sorted(named)}")
    if main not in providers:
        raise CompositionError(
            f"coworker {profile_name!r}: the model provider {main or '(unset)'!r} must be in "
            f"internal_only.auxiliary_providers {providers}: every auxiliary call, compression included, rides it")
    aux = config.get("auxiliary")
    for task, task_cfg in (aux.items() if isinstance(aux, dict) else ()):
        if not isinstance(task_cfg, dict):
            continue
        pin = str(task_cfg.get("provider") or "").strip().lower()
        if pin.startswith("custom:"):
            pin = pin.split(":", 1)[1].strip()
        if str(task_cfg.get("base_url") or "").strip() or pin not in ("", "auto", *providers):
            raise CompositionError(
                f"coworker {profile_name!r}: auxiliary.{task} is pinned off internal_only.auxiliary_providers "
                f"(provider {pin or '-'}, base_url {'set' if task_cfg.get('base_url') else '-'})")
    _set_dotted(config, "auxiliary.allowed_providers", list(providers))


# The sandbox substrate is a DATA switch: the spec's `substrate` selects one descriptor
# that keeps the terminal.backend value, the terminal.* key prefix egress/mount write
# into, and the veto's expected_backend derived from ONE source, so rendered sandbox
# settings and the veto's expected backend cannot drift.
@dataclass(frozen=True)
class _SubstrateDescriptor:
    substrate: str
    backend: str          # terminal.backend value; the veto's expected_backend is this same value
    terminal_prefix: str  # substrate-specific terminal.* key prefix (podman -> "docker")
    # How the fleet reaches the sandbox: "container" (a local rootless container the
    # docker-prefixed egress/mount writers configure) or "remote_ssh" (an OpenShell
    # sandbox reached over the builtin ssh backend, whose egress is a per-profile
    # `openshell policy` file, not a `docker_*` env). The render branches on this so
    # no container-mount key is emitted for a remote backend.
    kind: str = "container"

    def key(self, leaf: str) -> str:
        """Dotted config key a substrate-specific terminal leaf serialises into."""
        return f"terminal.{self.terminal_prefix}_{leaf}"

    def leaf(self, name: str) -> str:
        """Bare terminal.<leaf> name (for a ``terminal.get(...)`` membership check)."""
        return f"{self.terminal_prefix}_{name}"


_DEFAULT_SUBSTRATE = "podman"
_SUBSTRATE_DESCRIPTORS: dict[str, _SubstrateDescriptor] = {
    "podman": _SubstrateDescriptor(
        substrate="podman", backend="docker", terminal_prefix="docker", kind="container"),
    # OSH-F63: OpenShell-native sandbox per profile, reached over the builtin ssh
    # backend (terminal.backend: ssh; the veto's render-derived expected_backend is
    # this same "ssh"). No nested podman — egress is a per-profile openshell policy.
    "openshell": _SubstrateDescriptor(
        substrate="openshell", backend="ssh", terminal_prefix="ssh", kind="remote_ssh"),
}
_FLEET_GATES_PLUGIN = "nv-fleet-gates"
_FLEET_GATES_SETTINGS = "plugins.entries.nv-fleet-gates.settings"


def _resolve_substrate(data: dict[str, Any]) -> _SubstrateDescriptor:
    """Resolve the fleet spec's ``substrate`` DATA field to its descriptor.

    Absent -> ``podman`` (back-compat). A known value -> its descriptor. An unknown
    value -> ``CompositionError`` (fail closed). Called at the TOP of ``compose``,
    before any distribution is written, so an unknown substrate leaves no partial
    fleet on disk."""
    raw = data.get("substrate", _DEFAULT_SUBSTRATE)
    if isinstance(raw, str) and raw in _SUBSTRATE_DESCRIPTORS:
        return _SUBSTRATE_DESCRIPTORS[raw]
    known = ", ".join(sorted(_SUBSTRATE_DESCRIPTORS))
    raise CompositionError(
        f"unknown substrate {raw!r}: the fleet render supports [{known}]; a new "
        f"substrate is a new _SUBSTRATE_DESCRIPTORS entry plus its spec/fixtures"
    )


def _validate_sandbox_scope(data: dict[str, Any], descriptor: _SubstrateDescriptor) -> None:
    """Validate the top-level ``sandbox_scope`` DATA field for the remote-ssh
    substrate, at the TOP of ``compose`` before any distribution is written.

    OSH-F63 delivers ``profile`` (one OpenShell sandbox per profile; the default).
    ``session`` is a RECOGNISED value that fails closed — its per-session provider is
    deferred to the ``register_terminal_environment_provider`` path — so it raises
    naming that deferral rather than silently mis-rendering as ``profile``. Any other
    value is unknown. The container substrate has no ``sandbox_scope`` (its scope is
    container-per-session already), so the key is ignored there."""
    if descriptor.kind != "remote_ssh":
        return
    scope = data.get("sandbox_scope", "profile")
    if scope == "profile":
        return
    if scope == "session":
        raise CompositionError(
            "sandbox_scope 'session' is a recognised value but is deferred: its "
            "per-session OpenShell sandbox is rendered by the "
            "register_terminal_environment_provider provider path, which OSH-F63 does "
            "not build. Use sandbox_scope: profile (the default; one OpenShell sandbox "
            "per profile) — 'session' support ships with that provider."
        )
    raise CompositionError(
        f"unknown sandbox_scope {scope!r}: the openshell substrate supports "
        f"[profile]; 'session' is recognised but deferred to the provider path"
    )


def _reject_openshell_container_fields(data: dict[str, Any], descriptor: _SubstrateDescriptor) -> None:
    """Refuse a remote-ssh spec that sets container-only mount fields. The
    remote-ssh substrate skips the docker mount/egress writers, so honouring these
    would be impossible — failing closed here is safer than silently ignoring them."""
    if descriptor.kind != "remote_ssh":
        return
    unsupported = [
        key for key in ("shared_learnings_root", "workspace_root")
        if data.get(key) not in (None, "")
    ]
    if data.get("install_surfaces") not in (None, []):
        unsupported.append("install_surfaces")
    if unsupported:
        raise CompositionError(
            f"substrate 'openshell' does not support container mount fields: "
            f"{', '.join(unsupported)}; these bind into a local container that the "
            f"remote-ssh substrate does not create"
        )


def _enforce_session_driver(config: dict[str, Any], profile_name: str,
                            descriptor: _SubstrateDescriptor) -> None:
    """Force the fleet session-driver invariants onto one profile's ``config``
    (ISO-F15), rejecting any spec that fights them.

    ``terminal.backend`` is forced to ``descriptor.backend``: an omitted key is
    written (overriding the stock ``local`` default) and an explicit matching value
    is kept, but any other value — any other string or any non-string — raises
    ``CompositionError``. For a **container** substrate the shared-container-key
    (``terminal.<prefix>_shared_container_key``) is forced to the empty string: only
    an omitted key or the exact string ``""`` is accepted; every other value is
    refused the same way, including falsey non-strings (``False``/``0``/``[]``/
    ``{}``/``None``) that the config->env bridge would serialise to a NON-empty env
    string and so collapse per-profile container identity to one shared container. A
    **remote-ssh** substrate has no local container, so no shared-container-key is
    written and any inherited ``terminal.docker_*`` key is refused outright.
    The content type-check runs before any comparison, so a non-string YAML value
    raises ``CompositionError`` rather than a raw ``TypeError``. FLEET-F62 also
    derives the veto's ``expected_backend`` from ``descriptor.backend`` here — the
    SAME source that writes ``terminal.backend`` — so a worker cannot make the veto
    compare against a value it chose; emitted only for a profile that enables the
    veto, so a non-fleet spec gets no orphan settings block.
    """
    backend = descriptor.backend
    terminal = config.get("terminal")
    if isinstance(terminal, dict):
        if "backend" in terminal and not (
            isinstance(terminal["backend"], str)
            and terminal["backend"] == backend
        ):
            raise CompositionError(
                f"{profile_name}: terminal.backend must be {backend!r} "
                f"(the fleet's per-profile {descriptor.substrate} sandbox backend); "
                f"got {terminal['backend']!r}"
            )
        # A remote-ssh substrate has no local container, so any inherited/spec-declared
        # terminal.docker_* key cannot be honoured — refuse it rather than silently
        # serialize a dead key (fail closed, and keep the no-docker_* invariant true).
        if descriptor.kind == "remote_ssh":
            docker_keys = sorted(
                k for k in terminal if isinstance(k, str) and k.startswith("docker_")
            )
            if docker_keys:
                raise CompositionError(
                    f"{profile_name}: substrate 'openshell' does not support container "
                    f"terminal keys {docker_keys}; the remote-ssh backend has no local "
                    f"container to configure"
                )
        # The shared-container-key is a container-substrate concept: a remote-ssh
        # sandbox has no shared-container identity to collapse, so the guard and the
        # empty-string write below are container-only (no terminal.<prefix>_* key is
        # emitted for the remote-ssh substrate).
        if descriptor.kind == "container":
            shared_key_leaf = descriptor.leaf("shared_container_key")
            if shared_key_leaf in terminal and not (
                isinstance(terminal[shared_key_leaf], str)
                and terminal[shared_key_leaf] == ""
            ):
                raise CompositionError(
                    f"{profile_name}: terminal.{shared_key_leaf} must be "
                    f"empty; got {terminal[shared_key_leaf]!r}"
                )
    _set_dotted(config, "terminal.backend", backend)
    if descriptor.kind == "container":
        _set_dotted(config, descriptor.key("shared_container_key"), "")
    if _FLEET_GATES_PLUGIN in ((config.get("plugins") or {}).get("enabled") or []):
        _set_dotted(config, f"{_FLEET_GATES_SETTINGS}.expected_backend", backend)


# ISO-F14 egress lockdown (OPTION A). The render supplies the sandbox's egress
# posture DIRECTLY (proxy.enabled is false, so the stock iron-proxy apparatus is a
# no-op at the pin): the OneCLI proxy + CA-bundle env, one read-only CA mount, a
# pinned image and cgroup limits, and docker_persist_across_processes false. No raw
# credential is ever written — each provider name carries a non-secret placeholder
# and OneCLI injects the real value at request time.
_EGRESS_PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_EGRESS_NO_PROXY_VARS = ("NO_PROXY", "no_proxy")
_EGRESS_NO_PROXY_VALUE = "127.0.0.1,localhost,::1"
_EGRESS_CA_BUNDLE_VARS = (
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "HERMES_CA_BUNDLE",
    "DENO_CERT",
)
_EGRESS_PROVIDER_PLACEHOLDER = "onecli-injects-at-request-time"
# Swap-token keys would create a second credential path, so any HERMES_PROXY_TOKEN_*
# key in a spec is refused.
_EGRESS_FORBIDDEN_ENV_PREFIX = "HERMES_PROXY_TOKEN_"
# The OneCLI control-plane key authenticates the render to OneCLI and must stay
# host-only (C1, § Security condition 3). It is treated as a controlled egress name so
# EVERY host-env-forwarding path (docker_env, docker_forward_env, env_passthrough,
# docker_extra_args -e, provider_env) refuses it uniformly — never just one path.
_EGRESS_CONTROL_PLANE_VARS = ("ONECLI_API_KEY",)
# podman 3.4.4 has no host.docker.internal mapping, so a proxy address carrying the
# docker-desktop alias is rewritten to the literal docker0 bridge gateway IP.
_DOCKER_BRIDGE_HOST = "host.docker.internal"
_DOCKER_BRIDGE_IP = "172.17.0.1"
# A well-formed environment variable name. The docker backend strips whitespace off
# env names/values, so a controlled name is compared AFTER strip (a padded name would
# otherwise slip the collision check and become live at runtime).
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _normalize_proxy_addr(addr: str) -> str:
    return addr.replace(_DOCKER_BRIDGE_HOST, _DOCKER_BRIDGE_IP)


def _canon_host(host: str) -> str:
    """Canonical host form for the OSH-F64.b single-authority host:port guards: lower-cased,
    trailing root dot stripped, and the docker-desktop bridge alias folded to the literal docker0
    gateway IP (podman has no host.docker.internal mapping — the bridge resolves to 172.17.0.1).
    So `Host.Docker.Internal.:18255` and `172.17.0.1:18255` compare equal and neither can evade the
    dropped-OneCLI-hop comparison."""
    canon = host.strip().casefold().removesuffix(".")
    return _DOCKER_BRIDGE_IP if canon == _DOCKER_BRIDGE_HOST else canon


def _validate_egress_spec(egress: Any) -> dict[str, Any]:
    """Validate + normalise the spec's top-level ``egress:`` block into the
    parameters ``_enforce_egress`` writes. Fail-closed: a missing or malformed
    field raises ``CompositionError`` rather than rendering a half-formed egress
    posture. Every type-check precedes any use so a hostile YAML value raises
    ``CompositionError``, never a raw ``TypeError``."""
    if not isinstance(egress, dict):
        raise CompositionError(f"egress must be a mapping, got {type(egress).__name__}")

    def _req_str(key: str) -> str:
        val = egress.get(key)
        if not isinstance(val, str) or not val.strip():
            raise CompositionError(f"egress.{key} must be a non-empty string, got {val!r}")
        return val

    proxy_addr = _req_str("proxy_addr")
    ca_host_path = _req_str("ca_host_path")
    ca_container_path = _req_str("ca_container_path")
    sandbox_image = _req_str("sandbox_image")

    providers = egress.get("provider_env", [])
    if not isinstance(providers, list):
        raise CompositionError(
            f"egress.provider_env must be a list of names, got {type(providers).__name__}")
    reserved = (
        set(_EGRESS_PROXY_VARS) | set(_EGRESS_NO_PROXY_VARS)
        | set(_EGRESS_CA_BUNDLE_VARS) | set(_EGRESS_CONTROL_PLANE_VARS)
    )
    normalized_providers: list[str] = []
    for name in providers:
        if not isinstance(name, str):
            raise CompositionError(
                f"egress.provider_env entries must be strings, got {name!r}")
        stripped = name.strip()
        if not _ENV_NAME_RE.match(stripped):
            raise CompositionError(
                f"egress.provider_env entries must be valid env var names, got {name!r}")
        # A provider name that is itself a reserved egress control would clobber the proxy/CA
        # value with the placeholder (the provider loop runs last), or emit a forbidden token.
        if stripped in reserved or stripped.startswith(_EGRESS_FORBIDDEN_ENV_PREFIX):
            raise CompositionError(
                f"egress.provider_env must not name a reserved egress control, got {name!r}")
        normalized_providers.append(stripped)

    memory = egress.get("container_memory")
    if isinstance(memory, bool) or not isinstance(memory, int) or memory <= 0:
        raise CompositionError(
            f"egress.container_memory must be a positive integer (MiB), got {memory!r}")

    cpu = egress.get("container_cpu")
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or cpu <= 0:
        raise CompositionError(
            f"egress.container_cpu must be a positive number, got {cpu!r}")

    return {
        "proxy_url": "http://" + _normalize_proxy_addr(proxy_addr),
        "ca_host_path": ca_host_path,
        "ca_container_path": ca_container_path,
        "ca_mount": f"{ca_host_path}:{ca_container_path}:ro",
        "provider_env": normalized_providers,
        "sandbox_image": sandbox_image,
        "container_memory": memory,
        "container_cpu": cpu,
    }


def _targets_ca(entry: Any, ca_container_path: str) -> bool:
    """True iff a ``docker_volumes`` / ``-v`` entry mounts something AT
    ``ca_container_path`` — the container-dest field of ``host:container[:opts]``.
    A colon-less entry is a target-only spec whose single field IS the container dest."""
    parts = str(entry).split(":")
    dest = parts[1] if len(parts) >= 2 else parts[0]
    return dest == ca_container_path


def _egress_controlled_names(params: dict[str, Any]) -> set[str]:
    return (
        set(_EGRESS_PROXY_VARS)
        | set(_EGRESS_NO_PROXY_VARS)
        | set(_EGRESS_CA_BUNDLE_VARS)
        | set(_EGRESS_CONTROL_PLANE_VARS)
        | set(params["provider_env"])
    )


def _is_controlled_env_name(name: Any, controlled: set[str]) -> bool:
    if not isinstance(name, str):
        return False
    # Compare after strip: the docker backend strips whitespace off env names, so a
    # padded controlled name (" HTTPS_PROXY ") would otherwise slip this check and
    # become a live override at runtime.
    stripped = name.strip()
    return stripped in controlled or stripped.startswith(_EGRESS_FORBIDDEN_ENV_PREFIX)


def _extra_arg_env_name(tok: str, nxt: Any) -> Optional[str]:
    """The env var NAME a ``docker_extra_args`` token would set, or None. Handles the
    separate (``-e KEY``), joined (``--env=KEY``) and attached (``-eKEY``) forms."""
    if tok in ("-e", "--env"):
        return str(nxt).split("=", 1)[0] if nxt is not None else ""
    if tok.startswith("--env="):
        return tok[len("--env="):].split("=", 1)[0]
    if tok.startswith("-e") and tok != "-e":
        rest = tok[2:]
        rest = rest.removeprefix("=")
        return rest.split("=", 1)[0]
    return None


def _extra_arg_mount_dest(tok: str, nxt: Any) -> Optional[str]:
    """The container destination a ``docker_extra_args`` mount token targets, or None.
    Handles ``-v``/``--volume`` (separate, joined, attached) and ``--mount`` (its
    ``dst=``/``destination=``/``target=`` field). A colon-less ``-v`` spec is a
    target-only anonymous volume whose single field IS the container destination
    (``-v /p`` mounts an anonymous volume AT ``/p``), so it must not read as "no mount"."""
    spec: Optional[str] = None
    is_mount = False
    if tok in ("-v", "--volume"):
        spec = None if nxt is None else str(nxt)
    elif tok.startswith("--volume="):
        spec = tok[len("--volume="):]
    elif tok.startswith("-v") and tok != "-v":
        rest = tok[2:]
        spec = rest.removeprefix("=")
    elif tok == "--mount":
        spec, is_mount = (None if nxt is None else str(nxt)), True
    elif tok.startswith("--mount="):
        spec, is_mount = tok[len("--mount="):], True
    if spec is None:
        return None
    if is_mount:
        for field in spec.split(","):
            key, _, value = field.partition("=")
            if key.strip() in ("dst", "destination", "target"):
                return value.strip()
        return None
    parts = spec.split(":")
    if len(parts) == 1:
        return parts[0]
    return parts[1]


def _consumes_next_extra_arg(tok: str) -> bool:
    """True for the value-taking flag spellings whose value is the NEXT token, so the
    scan skips it (an attached/joined form carries its value in the same token)."""
    return tok in ("-e", "--env", "-v", "--volume", "--mount")


def _assert_extra_args_egress_safe(extra: list[Any], params: dict[str, Any],
                                   profile_name: str, controlled: set[str]) -> None:
    """Reject a ``docker_extra_args`` list that would inject a competing egress control
    the render does not own: a non-string entry (the backend drops it, shifting the
    argv into a valid override), a controlled env var (any ``-e``/``--env`` spelling),
    an ``--env-file`` (its contents are opaque here), a network override, an override
    of the pinned resource limits, or ANY mount at the CA path (the render owns that
    mount via ``docker_volumes``, so even a duplicate canonical one is refused)."""
    ca_container_path = params["ca_container_path"]
    # Reject non-strings up front: the backend discards them, which would shift a value
    # token (e.g. `["-e", 7, "HTTPS_PROXY=…"]`) into a valid override the scan below
    # would otherwise consume as `-e`'s (harmless) value.
    for tok in extra:
        if not isinstance(tok, str):
            raise CompositionError(
                f"{profile_name}: terminal.docker_extra_args entries must be strings, got {tok!r}")
    # Default-deny: apply ISO-F13's mount-safe allowlist to EVERY profile. The DEFAULT profile skips
    # _enforce_mount_composition (which runs the allowlist for coworkers), and under OPTION A
    # (proxy.enabled:false) the runtime egress guards are inert, so this offline belt is the sole gate
    # for a DEFAULT profile's docker_extra_args — the allowlist refuses an engine-socket -v, --tmpfs,
    # --use-api-socket, --privileged, --rootfs, a positional image, and anything else not vetted. The
    # egress-specific checks below still reject an ALLOWLISTED flag that overrides a managed control
    # (--memory/--cpus resource pins) or a controlled env name / network.
    _reject_disallowed_extra_args(extra, profile_name)
    i = 0
    while i < len(extra):
        tok = extra[i]
        nxt = extra[i + 1] if i + 1 < len(extra) else None

        if tok in ("--network", "--net") or tok.startswith(("--network=", "--net=")):
            raise CompositionError(
                f"{profile_name}: egress collision — docker_extra_args must not set the container "
                f"network ({tok!r}); the fleet topology is render-owned")
        # -m is the only single-dash `-m*` podman flag (memory), so its attached form
        # (`-m512m`) is caught by the prefix alongside --memory/--cpus.
        if tok in ("--memory", "--cpus") or tok.startswith(("--memory=", "--cpus=", "-m")):
            raise CompositionError(
                f"{profile_name}: egress collision — docker_extra_args must not override the pinned "
                f"resource limits ({tok!r})")
        if tok == "--env-file" or tok.startswith("--env-file="):
            raise CompositionError(
                f"{profile_name}: egress collision — docker_extra_args must not pass --env-file "
                f"(its contents can smuggle a controlled egress var)")

        env_name = _extra_arg_env_name(tok, nxt)
        if env_name is not None and _is_controlled_env_name(env_name, controlled):
            raise CompositionError(
                f"{profile_name}: egress collision — docker_extra_args sets a controlled env var "
                f"({env_name!r})")

        dest = _extra_arg_mount_dest(tok, nxt)
        if dest is not None and dest == ca_container_path:
            raise CompositionError(
                f"{profile_name}: egress collision — docker_extra_args must not mount at the CA path "
                f"{ca_container_path!r}; the render owns that mount")

        i += 2 if _consumes_next_extra_arg(tok) else 1


# health: allow CC -- one ordered fail-closed check per egress key, each type check before its membership test, all before Phase B writes anything
def _assert_egress_safe(config: dict[str, Any], params: dict[str, Any], profile_name: str,
                        descriptor: _SubstrateDescriptor) -> None:
    """Fail-closed pre-pass (ISO-F14): refuse a resolved profile whose merged
    inputs would fight the render-owned egress posture, BEFORE any profile is
    written, so a collision on a late-resolved profile (DEFAULT is validated last)
    leaves no partial fleet on disk. Pure — mutates nothing; ``_enforce_egress``
    does the writing in the Phase-B loop once every profile has passed. Every
    type-check precedes membership so a hostile YAML value raises
    ``CompositionError``, never a raw ``TypeError``. The substrate-specific terminal
    key names (env/forward_env/volumes/extra_args) come from ``descriptor``."""
    terminal = config.get("terminal")
    if not isinstance(terminal, dict):
        return
    controlled = _egress_controlled_names(params)

    env = terminal.get(descriptor.leaf("env"))
    if env is not None:
        if not isinstance(env, dict):
            raise CompositionError(
                f"{profile_name}: terminal.docker_env must be a mapping, got {type(env).__name__}")
        for key in env:
            if _is_controlled_env_name(key, controlled):
                raise CompositionError(
                    f"{profile_name}: egress collision on terminal.docker_env[{key!r}] — the render "
                    f"owns the egress env; remove it from the spec")

    fwd = terminal.get(descriptor.leaf("forward_env"))
    if fwd is not None:
        if not isinstance(fwd, list):
            raise CompositionError(
                f"{profile_name}: terminal.docker_forward_env must be a list, "
                f"got {type(fwd).__name__}")
        for name in fwd:
            if not isinstance(name, str):
                raise CompositionError(
                    f"{profile_name}: terminal.docker_forward_env entries must be strings, "
                    f"got {name!r}")
            # C1 (FLEET-F62): the render forwards EXACTLY the four proxy spellings by name so the
            # live token-bearing value wins over the docker_env placeholder at exec; an exact
            # proxy spelling is therefore allowed. Every OTHER controlled name — a padded proxy
            # alias, a CA var, NO_PROXY, a provider name, the ONECLI_API_KEY control-plane key,
            # or a swap token — still collides via the controlled-name check below.
            if name in _EGRESS_PROXY_VARS:
                continue
            if _is_controlled_env_name(name, controlled):
                raise CompositionError(
                    f"{profile_name}: egress collision — docker_forward_env forwards a controlled "
                    f"egress var ({name!r})")

    # env_passthrough is another host-env-forwarding path (values ride into the sandbox at
    # exec), so a controlled name there would override the rendered proxy/CA env.
    passthrough = terminal.get("env_passthrough")
    if passthrough is not None:
        if not isinstance(passthrough, list):
            raise CompositionError(
                f"{profile_name}: terminal.env_passthrough must be a list, "
                f"got {type(passthrough).__name__}")
        for name in passthrough:
            if _is_controlled_env_name(name, controlled):
                raise CompositionError(
                    f"{profile_name}: egress collision — env_passthrough forwards a controlled "
                    f"egress var ({name!r})")

    volumes = terminal.get(descriptor.leaf("volumes"))
    if volumes is not None:
        if not isinstance(volumes, list):
            raise CompositionError(
                f"{profile_name}: terminal.docker_volumes must be a list, "
                f"got {type(volumes).__name__}")
        for v in volumes:
            if _targets_ca(v, params["ca_container_path"]):
                raise CompositionError(
                    f"{profile_name}: egress collision on the CA mount — a mount targets "
                    f"{params['ca_container_path']!r}; the render owns the CA mount, so no profile "
                    f"may declare one and no composed mount may resolve to that path")

    extra = terminal.get(descriptor.leaf("extra_args"))
    if extra is not None:
        if not isinstance(extra, list):
            raise CompositionError(
                f"{profile_name}: terminal.docker_extra_args must be a list, "
                f"got {type(extra).__name__}")
        _assert_extra_args_egress_safe(extra, params, profile_name, controlled)


def _enforce_egress(config: dict[str, Any], params: dict[str, Any], profile_name: str,
                    descriptor: _SubstrateDescriptor) -> None:
    """Force the OPTION-A egress posture onto one profile's ``config`` (ISO-F14),
    overwriting a declared leaf and inserting an omitted one alike (mirrors
    ``_enforce_retention``). Runs in the Phase-B write loop after
    ``_assert_egress_safe`` has cleared every profile, so it never rejects here —
    the CA-divergence guard below is defensive and unreachable for a spec that
    passed the pre-pass. The substrate-specific terminal key names (env/image/
    persist/volumes) come from ``descriptor``; ``container_memory``/``container_cpu``
    are backend-neutral resource pins and stay literal."""
    _set_dotted(config, "proxy.enabled", False)

    current_env = _get_dotted(config, descriptor.key("env"))
    env = dict(current_env) if isinstance(current_env, dict) else {}
    for var in _EGRESS_PROXY_VARS:
        env[var] = params["proxy_url"]
    for var in _EGRESS_NO_PROXY_VARS:
        env[var] = _EGRESS_NO_PROXY_VALUE
    for var in _EGRESS_CA_BUNDLE_VARS:
        env[var] = params["ca_container_path"]
    for name in params["provider_env"]:
        env[name] = _EGRESS_PROVIDER_PLACEHOLDER
    _set_dotted(config, descriptor.key("env"), env)

    # C1 (FLEET-F62): forward EXACTLY the four proxy spellings BY NAME so the docker
    # client resolves each to the live token-bearing value from the per-profile secret
    # scope at exec, winning over the tokenless placeholder written above. The render
    # owns docker_forward_env like it owns the egress docker_env, so it is set to
    # exactly the four (any spec-declared forward_env is overwritten). Name-only — no
    # value is written here; the value travels through the client subprocess env.
    _set_dotted(config, descriptor.key("forward_env"), list(_EGRESS_PROXY_VARS))

    _set_dotted(config, descriptor.key("persist_across_processes"), False)
    _set_dotted(config, "terminal.container_memory", params["container_memory"])
    _set_dotted(config, "terminal.container_cpu", params["container_cpu"])
    _set_dotted(config, descriptor.key("image"), params["sandbox_image"])

    ca_container_path = params["ca_container_path"]
    ca_mount = params["ca_mount"]
    current_vols = _get_dotted(config, descriptor.key("volumes"))
    kept: list[Any] = []
    for v in (current_vols if isinstance(current_vols, list) else []):
        if _targets_ca(v, ca_container_path):
            if str(v) != ca_mount:
                raise CompositionError(
                    f"{profile_name}: egress collision on the CA mount — a divergent source targets "
                    f"{ca_container_path!r}")
            continue  # drop every CA-target entry; exactly one canonical is re-appended below
        kept.append(v)
    kept.append(ca_mount)
    _set_dotted(config, descriptor.key("volumes"), kept)


# --- OSH-F63 openshell (remote-ssh) substrate render -----------------------
#
# The openshell substrate reaches one OpenShell sandbox per profile over the
# builtin ssh backend. Unlike the container path there is no local container to
# configure: the per-profile egress posture is a standalone `openshell policy`
# file, and the terminal block carries the builtin ssh coordinates (host/user/
# port/key-path). Materialising the on-box `openshell policy` from that file, and
# installing the ssh-config/ProxyCommand, are operator provisioning steps — not
# render steps.

_OPENSHELL_SSH_USER = "sandbox"
_OPENSHELL_SSH_PORT = 22
# Hosts/host:ports that must never be a policy tool-egress allow. Compared by
# PARSED (host, port) — a host-only value is matched against _OPENSHELL_FORBIDDEN_HOSTS,
# a specific hop against _OPENSHELL_FORBIDDEN_HOSTPORTS — so a wildcard CIDR or the
# gateway/control-plane hop cannot slip past a substring check. :10256 is the OneCLI
# control plane, :8080 the OpenShell gateway control plane (denied to workers), :22 the
# ssh control path (INBOUND via the proxy socket, never an egress target).
_OPENSHELL_FORBIDDEN_HOSTS = frozenset({
    "host.openshell.internal", "0.0.0.0/0", "::/0", "0.0.0.0", "::", "*",
})
_OPENSHELL_FORBIDDEN_HOSTPORTS = frozenset({("172.17.0.1", 10256), ("172.17.0.1", 22)})


def _openshell_keys_dir() -> Path:
    """Directory the per-profile ssh key PATHS are rooted at — under the gateway
    ``$HERMES_HOME`` (render-time ``get_hermes_home()``). The render writes a path
    here per profile AND creates each as an empty 0600 placeholder file; it never
    writes key material (the builtin ssh backend takes ``-i <path>``, and on the
    OpenShell lane auth rides the mTLS proxy so the key is present-for-contract,
    unused)."""
    return get_hermes_home() / "openshell" / "keys"


def _openshell_sandbox_name(fleet_name: str, profile_name: str) -> str:
    """The BARE OpenShell sandbox name for a profile: ``<fleet>-<profile>``. This is
    the provision plan's ``openshell sandbox create --name`` / ``ssh-config`` /
    ``delete`` target."""
    return f"{fleet_name}-{profile_name}"


def _openshell_ssh_alias(fleet_name: str, profile_name: str, workspace: Optional[str] = None) -> str:
    """The ssh-config Host alias ``openshell sandbox ssh-config`` emits for a
    profile's sandbox: ``openshell-<fleet>-<profile>``. This is what the render
    writes as ``terminal.ssh_host`` AND as the veto's managed ``expected_ssh_host``
    anchor (they must agree — the veto compares ``TERMINAL_SSH_HOST`` to it); the bare
    sandbox name (``_openshell_sandbox_name``) is the provision plan's ``--name`` the
    alias resolves to. AC-4 joins them by requiring ``ssh_host == openshell-<name>``.

    OpenShell 0.1.x: ``ssh-config`` emits ``Host openshell-<name>.<workspace>``
    (refs/OpenShell@v0.1.2 crates/openshell-cli/src/ssh.rs:1980-1982), so an
    ``openshell_api: "0.1"`` fleet passes its workspace and the alias gains the suffix."""
    alias = f"openshell-{_openshell_sandbox_name(fleet_name, profile_name)}"
    return f"{alias}.{workspace}" if workspace else alias


def _prepare_openshell_ssh_keys(keys_dir: Path, profile_names: list[str]) -> None:
    """Fail-closed, ALL-OR-NOTHING creation of every profile's ssh_key placeholder,
    run ONCE before the Phase-B write loop emits any distribution. Two passes: first
    validate every target (a dangling symlink is invisible to ``Path.exists()``, so a
    later ``touch`` would follow it and write outside the render-owned keys dir; a
    pre-existing non-empty or non-regular file is refused), THEN create/chmod each.
    A collision on ANY profile raises before a single config is written, so a partial
    fleet can never be left on disk (the placeholder is empty 0600 — no key material;
    auth rides the mTLS proxy, the builtin ``-i <path>`` contract only needs it to
    exist)."""
    keys_dir.mkdir(parents=True, exist_ok=True)
    targets = [(name, keys_dir / name) for name in profile_names]
    for profile_name, key_path in targets:
        if key_path.is_symlink():
            raise CompositionError(
                f"{profile_name}: ssh_key placeholder {key_path} is a symlink; refusing to follow it")
        if key_path.exists() and (not key_path.is_file() or key_path.stat().st_size != 0):
            raise CompositionError(
                f"{profile_name}: ssh_key placeholder {key_path} must be an empty regular file")
    for _profile_name, key_path in targets:
        if not key_path.exists():
            key_path.touch(mode=0o600)
        key_path.chmod(0o600)


def _enforce_openshell_ssh(config: dict[str, Any], profile_name: str, fleet_name: str,
                           keys_dir: Path, workspace: Optional[str] = None) -> None:
    """Write one coworker's builtin-ssh terminal block for its OWN OpenShell sandbox:
    a distinct ``ssh_host`` (the ssh-config alias ``openshell-<fleet>-<profile>``), a
    uniform ``ssh_user``/``ssh_port``, and an ``ssh_key`` PATH under ``keys_dir``
    (distinct leaf per profile). Config-only: the placeholder files themselves are
    created up front by ``_prepare_openshell_ssh_keys`` (all-or-nothing, before any
    write), so this never mutates the filesystem."""
    _set_dotted(config, "terminal.ssh_host", _openshell_ssh_alias(fleet_name, profile_name, workspace))
    _set_dotted(config, "terminal.ssh_user", _OPENSHELL_SSH_USER)
    _set_dotted(config, "terminal.ssh_port", _OPENSHELL_SSH_PORT)
    _set_dotted(config, "terminal.ssh_key", str(keys_dir / profile_name))


# OSH-F64.b (AC-OSH-F64.b-2): the inference endpoint's rules must be EXACTLY these four
# method+paths — no wildcard, no extra verb — so the single-authority endpoint cannot be widened.
_OSH_F64B_INFERENCE_RULES = [
    {"allow": {"method": "POST", "path": "/v1/chat/completions"}},
    {"allow": {"method": "POST", "path": "/v1/messages"}},
    {"allow": {"method": "POST", "path": "/v1/responses"}},
    {"allow": {"method": "GET", "path": "/v1/models"}},
]
# OSH-F64.b: the OpenShell-side real inference credential key, held by the APF
# credential-rewrite provider — it must NEVER appear in any rendered sandbox config (the
# sandbox holds only the fixed rewrite-trigger placeholder). AC-OSH-F64.b-4 asserts it absent.
_OSH_F64B_REAL_CRED_KEY = "COMPATIBLE_API_KEY"
# OSH-F64.b: the SINGLE fixed routing-trigger placeholder (ADR §D3(A)). The OpenShell L7
# credential rewrite fires on this exact literal and no other, so a differing value would send
# the request unrewritten (upstream 401); the render requires the spec declare exactly this.
_OSH_F64B_ROUTING_PLACEHOLDER = "sk-OPENSHELL-PROXY-REWRITE"
# OSH-F64.b: the in-process Hermes model-call interpreter (ADR §D2). The gateway sandbox issues
# the inference POST as a Python HTTP request, not a curl shell-out, so the gateway policy's
# executable allow-list must permit this binary or the policy-allowed REST endpoint is
# unreachable by the actual process.
_OSH_F64B_MODEL_CALL_BINARY = "/opt/hermes/.venv/bin/python"
# UPG-F69.c (D15): OpenShell matches the RESOLVED executable, and on the v0.22.5 lane image the venv python
# resolves here (on 8.31 it was /usr/bin/python3.13, which /usr/bin/python3* covers). Exact path, never a glob:
# change it when the image's uv-python build changes.
_OSH_F64B_MODEL_CALL_BINARY_V0225 = "/opt/hermes/uv-python/cpython-3.14.4-linux-x86_64-gnu/bin/python3.14"
# UPG-F69.c (D16): v0.22.5 core respawns the gateway on PM's store python (hermes_cli/_launchers.py:49), and the
# lane image bakes that store read-only at /opt/hermes/tools, so this is the binary that makes the model call.
# Exact path, never a glob: change it when the image's store build changes.
_OSH_F64B_MODEL_CALL_STORE_PYTHON = "/opt/hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3.14"
# OSH-F64.b: the per-request attribution carrier. Under chat_completions custom-provider
# extra_headers reach the request (run_agent.py:6437 skips them only for anthropic_messages/
# bedrock_converse); both profile children share the one gateway sandbox, so a per-request
# header — not per-sandbox identity — distinguishes them in the OpenShell/inference logs.
_OSH_F64B_PROFILE_HEADER = "X-Hermes-Profile"
# OSH-F64.b: the ONLY api_modes an inference provider may use under single authority. Both are
# OpenAI-SDK HTTP-endpoint calls through the OpenShell REST route (chat_completions → POST
# /v1/chat/completions, codex_responses → POST /v1/responses — both in the 4-path allow-set) AND
# preserve custom-provider extra_headers (run_agent.py:6437), so the X-Hermes-Profile attribution
# header (§D3(B)) survives. The excluded modes break one of those: anthropic_messages /
# bedrock_converse strip extra_headers; codex_app_server runs Codex's own subprocess model/tool
# loop (run_agent.py:3391, 3600) — it bypasses the policy-allowed REST endpoint and the attribution
# header entirely, so the single-authority invariant does not hold. The validator fail-closes on
# any api_mode outside this set rather than render an un-attributable or off-route provider.
_OSH_F64B_INFERENCE_API_MODES = frozenset({"chat_completions", "codex_responses"})
# OSH-F64.b (§D1): the superseded OneCLI data-plane hop. The base egress host-guard
# (_assert_openshell_host_allowed) rejects only control-plane / gateway / wildcard / inbound-ssh
# hosts, so it does NOT by itself keep 18255 off a GATED fleet — the single-authority invariant
# (AC-OSH-F64.b-1: no 172.17.0.1:18255 endpoint anywhere) is enforced separately on the gated
# path for the broker, the inference route and every type-opted provider endpoint, so an omitted
# proxy_addr or a provider opt-in cannot reintroduce the dropped tunnel hop.
_OSH_F64B_ONECLI_HOP = ("172.17.0.1", 18255)
# OSH-F64.b (§D1 / AC-OSH-F64.b-1): the lane control-plane broker is the ONE host:port permitted
# to render as a raw tls:skip passthrough under the single-authority posture. Any other broker
# value would render a raw hop AC-1 forbids, so the gated path pins the broker to exactly this.
_OSH_F64B_BROKER_HOP = ("172.17.0.1", 18777)
# OSH-F64.e: `egress.inference_provider.mode`. `managed` (the default when absent) is the OSH-F64.b
# render; `direct` targets the upstream as an ordinary protocol:rest endpoint, because OpenShell
# intercepts the managed host before the policy engine (proxy.rs:614 vs :651), so no rendered rule
# can decide a path there.
_OSH_F64E_MODES = frozenset({"managed", "direct"})
_OSH_F64E_MANAGED_HOST = "inference.local"
# The lane's existing OpenShell providers. Reusing either as the direct credential provider would
# re-attach the managed route (compatible-endpoint) or a GitHub credential to the gateway sandbox.
_OSH_F64E_RESERVED_PROVIDERS = frozenset({"compatible-endpoint", "github"})
_OSH_F64E_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# `sandbox create --env` refuses this prefix (openshell-cli run.rs:4001).
_OSH_F64E_RESERVED_ENV_PREFIX = "OPENSHELL_"
# OpenShell's canonical resolve placeholder (openshell-core secrets.rs:9, :489-491). The relay
# resolves it for an attached provider's key, falling back from the per-revision form to this
# canonical alias (secrets.rs:212-219), and rejects an unresolvable one rather than forwarding it.
# Concatenated so that no shipped file carries the placeholder prefix as one literal.
_OSH_F64E_PLACEHOLDER_PREFIX = "openshell:" + "resolve:env:"
# The delegation.request_overrides keys that carry a route, a credential or request headers.
_OSH_F64E_OVERRIDE_ROUTE_KEYS = ("api_key", "base_url", "provider", "api_mode",
                                 "default_headers", "extra_headers", "headers")


def _validate_openshell_inference_provider(block: Any) -> dict[str, Any]:
    """Validate the OSH-F64.b ``egress.inference_provider`` block — the spec-gated trigger
    for the single-authority inference posture (ADR §D1/§D3/§D4). Fail-closed on a
    missing/malformed field. Returns the normalized dict the render reads: ``provider`` (the
    Hermes config provider key — ``providers.<provider>``; the APF endpoint carries no provider
    field), ``base_url`` (an https URL whose
    path is ``/v1`` — the OpenAI SDK posts ``{base_url}/chat/completions``, so ``/v1`` reaches
    the policy-allowed ``/v1/chat/completions``), ``api_mode``, ``model_id``,
    ``rewrite_placeholder`` (the FIXED routing api_key literal, identical across profiles —
    not an identity), and ``attribution_tag_prefix`` (the per-profile tag is
    ``<prefix>-<role>``).

    OSH-F64.e: the optional ``mode`` selects the route — ``managed`` (absent) is the above;
    ``direct`` instead requires ``upstream_base_url`` (== ``base_url``, never the managed host),
    ``credential_provider`` (the OpenShell provider attached to the gateway sandbox),
    ``credential_env`` (the credential key NAME) and ``gateway_image``, and refuses
    ``rewrite_placeholder``. Both modes return the rendered ``api_key``: the managed trigger
    literal, or OpenShell's resolve placeholder for ``credential_env``."""
    if not isinstance(block, dict):
        raise CompositionError(
            f"egress.inference_provider must be a mapping, got {type(block).__name__}")

    def _req(key: str) -> str:
        val = block.get(key)
        if not isinstance(val, str) or not val.strip():
            raise CompositionError(
                f"egress.inference_provider.{key} must be a non-empty string, got {val!r}")
        if any(c in val for c in "\n\r\x00"):
            raise CompositionError(
                f"egress.inference_provider.{key} must not contain control characters, got {val!r}")
        return val.strip()

    mode = block.get("mode", "managed")
    if not isinstance(mode, str) or mode not in _OSH_F64E_MODES:
        raise CompositionError(
            f"egress.inference_provider.mode must be one of {sorted(_OSH_F64E_MODES)} "
            f"(absent = managed), got {mode!r}")
    provider = _req("provider")
    base_url = _req("base_url")
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.hostname:
        raise CompositionError(
            f"egress.inference_provider.base_url must be an https URL with a host, got {base_url!r}")
    # No userinfo/query/fragment: a credential embedded in the URL (user:pass@) would be a real
    # secret in a rendered config; a query/fragment on a provider base is malformed.
    if parts.username or parts.password:
        raise CompositionError(
            f"egress.inference_provider.base_url must not embed credentials (userinfo), got {base_url!r}")
    if parts.query or parts.fragment:
        raise CompositionError(
            f"egress.inference_provider.base_url must not carry a query or fragment, got {base_url!r}")
    # The /v1 path is required so the OpenAI SDK's {base_url}/chat/completions lands on the
    # policy-allowed /v1/chat/completions rather than /chat/completions.
    if parts.path.rstrip("/") != "/v1":
        raise CompositionError(
            f"egress.inference_provider.base_url must carry a /v1 path, got path {parts.path!r}")
    # api_mode must be an endpoint-backed, header-preserving mode (allow-list, not a block-list):
    # a mode that strips extra_headers drops the X-Hermes-Profile attribution (§D3(B)), and
    # codex_app_server runs its own subprocess loop off the policy-allowed REST route — either
    # breaks single authority, so fail-closed on anything outside the set.
    api_mode = _req("api_mode")
    if api_mode not in _OSH_F64B_INFERENCE_API_MODES:
        raise CompositionError(
            f"egress.inference_provider.api_mode {api_mode!r} is not permitted under the "
            f"single-authority posture; use an endpoint-backed, header-preserving api_mode "
            f"({', '.join(sorted(_OSH_F64B_INFERENCE_API_MODES))}) — other modes either strip the "
            f"X-Hermes-Profile attribution header (run_agent.py:6437) or run off the policy-allowed "
            f"REST route (codex_app_server, run_agent.py:3391)")
    if mode == "direct":
        return _validate_direct_inference_fields(block, _req, provider, base_url, api_mode)
    rewrite_placeholder = _req("rewrite_placeholder")
    if _OSH_F64B_REAL_CRED_KEY in rewrite_placeholder:
        raise CompositionError(
            f"egress.inference_provider.rewrite_placeholder must be a non-secret placeholder, "
            f"not the real credential {_OSH_F64B_REAL_CRED_KEY}")
    # Routing fires only on the exact fixed literal; a differing placeholder loses credential
    # rewrite at the boundary (upstream 401), so the render requires exactly it.
    if rewrite_placeholder != _OSH_F64B_ROUTING_PLACEHOLDER:
        raise CompositionError(
            f"egress.inference_provider.rewrite_placeholder must be the fixed routing trigger "
            f"{_OSH_F64B_ROUTING_PLACEHOLDER!r} (the literal the OpenShell L7 credential rewrite "
            f"fires on, identical across profiles), got {rewrite_placeholder!r}")
    return {
        "mode": "managed",
        "provider": provider,
        "base_url": base_url,
        "api_mode": api_mode,
        "model_id": _req("model_id"),
        "rewrite_placeholder": rewrite_placeholder,
        "api_key": rewrite_placeholder,
        "attribution_tag_prefix": _req("attribution_tag_prefix"),
    }


def _is_managed_inference_host(host: str) -> bool:
    return _canon_host(host) == _OSH_F64E_MANAGED_HOST


def _validate_direct_inference_fields(block: dict[str, Any], req: Callable[[str], str],
                                      provider: str, base_url: str,
                                      api_mode: str) -> dict[str, Any]:
    """The ``mode: direct`` half of ``_validate_openshell_inference_provider`` (OSH-F64.e §D1).
    ``base_url`` has already passed the shared https + ``/v1`` grammar; ``upstream_base_url``
    must equal it, so the policy endpoint, the provider config and the attached credential all
    name one upstream."""
    upstream_base_url = req("upstream_base_url")
    if upstream_base_url != base_url:
        raise CompositionError(
            f"egress.inference_provider.upstream_base_url {upstream_base_url!r} must equal "
            f"base_url {base_url!r} in direct mode (one upstream for the policy endpoint and the "
            f"provider config)")
    if _is_managed_inference_host(urlsplit(upstream_base_url).hostname or ""):
        raise CompositionError(
            f"egress.inference_provider.upstream_base_url must not name the managed host "
            f"{_OSH_F64E_MANAGED_HOST} in direct mode: OpenShell intercepts it before the policy "
            f"engine, so the rendered path rules would not govern it")
    if "rewrite_placeholder" in block:
        raise CompositionError(
            "egress.inference_provider.rewrite_placeholder is refused in direct mode: the managed "
            "trigger literal carries no OpenShell resolve marker, so the relay would forward it "
            "unresolved")
    credential_provider = _safe_name("egress.inference_provider.credential_provider",
                                     req("credential_provider"))
    if credential_provider in _OSH_F64E_RESERVED_PROVIDERS:
        raise CompositionError(
            f"egress.inference_provider.credential_provider {credential_provider!r} is reserved "
            f"({', '.join(sorted(_OSH_F64E_RESERVED_PROVIDERS))} are the lane's existing "
            f"providers); declare a dedicated generic provider for the direct route")
    credential_env = req("credential_env")
    if not _OSH_F64E_ENV_KEY_RE.match(credential_env):
        raise CompositionError(
            f"egress.inference_provider.credential_env must be a credential key NAME matching "
            f"[A-Za-z_][A-Za-z0-9_]*, got {credential_env!r}")
    if credential_env.startswith(_OSH_F64E_RESERVED_ENV_PREFIX):
        raise CompositionError(
            f"egress.inference_provider.credential_env {credential_env!r} uses the reserved "
            f"OpenShell env prefix {_OSH_F64E_RESERVED_ENV_PREFIX}")
    return {
        "mode": "direct",
        "provider": provider,
        "base_url": base_url,
        "upstream_base_url": upstream_base_url,
        "api_mode": api_mode,
        "model_id": req("model_id"),
        "credential_provider": credential_provider,
        "credential_env": credential_env,
        "gateway_image": req("gateway_image"),
        "api_key": f"{_OSH_F64E_PLACEHOLDER_PREFIX}{credential_env}",
        "attribution_tag_prefix": req("attribution_tag_prefix"),
    }


# ---------------------------------------------------------------------------------------------
# OpenShell 0.1.x render (``egress.openshell_api: "0.1"``). The 0.0.72 render above stays
# byte-identical (no key / "0.0"); this mode targets the 0.1.2 Kubernetes driver.
#  - Inference (5c): inference.local and the sk-OPENSHELL-PROXY-REWRITE trigger are gone in 0.1
#    (refs/OpenShell@v0.1.2 docs/upgrade/0-1-0.mdx:95). Profiles call the provider's NATIVE
#    URL. api_key is ``${env:<credential_env>}``, which Hermes expands at load
#    (hermes_cli/config.py:2878). Inside an OpenShell sandbox that env holds the revision-scoped
#    OpenShell placeholder (never the key), which the supervisor proxy swaps for the
#    key on the profile endpoint only. A hard-coded canonical (unrevisioned) placeholder
#    does NOT resolve for endpoint-bound credentials (crates/openshell-core/src/secrets.rs:433-443).
#    In the hermes-gateway-agent pod (a plain Deployment, where every profile's Hermes process
#    runs in the ssh topology) the env named by ``hermes_key_env`` (default: credential_env)
#    holds the real key, injected by the deployment (for example as ANTHROPIC_AUTH_TOKEN, which a
#    spec then names in ``hermes_key_env``).
#  - Policy (5d): no raw tls:skip hops, no 172.17.0.1, no inference endpoint in user policy
#    (the attached provider profile composes ``_provider_<name>``). Catalog providers bind as
#    ``--provider`` attachments; their egress comes from the imported profile, not the user policy.
#  - Legacy seccomp (5f): worker profiles must not open TCP listeners
#    (openshell/legacy_seccomp.py).
#  - Placeholder passthrough (5g): NOT rendered in the ssh topology. Hermes runs in the
#    gateway-agent pod and reaches workers over the builtin ssh backend, which never applies
#    terminal.env_passthrough (tools/environments/base.py:635). OpenShell injects provider
#    placeholders straight into every exec/ssh session (crates/openshell-sandbox/src/
#    boundary_exec.rs:158-185), so tool commands in the worker already see them. Passing a
#    credential name through in the gateway-agent pod would instead export a REAL value to local
#    children, so the render refuses provider and inference credential names in env_passthrough.
# ---------------------------------------------------------------------------------------------
_OPENSHELL_API_LEGACY = "0.0"
_OPENSHELL_API_V01 = "0.1"
_OSH_V01_EGRESS_KEYS = frozenset({
    "openshell_api", "sandbox_image", "inference_provider", "workspace",
    "filesystem_read_only", "filesystem_read_write", "anonymous_reads", "binaries",
    # Accepted for spec compatibility (the remote-mode spec shape): inference_route must equal the
    # provider-profile endpoint; pinned_offline_lane only disables firecrawl and the install scan
    # (the OneCLI chain-dial never renders when inference_provider is set).
    "inference_route", "pinned_offline_lane",
    # Optional GET-only egress to a package mirror. Default: none.
    "package_mirror",
    # The sandbox main process (the trailing `-- CMD` of `sandbox create`). Default sleep infinity
    # (the broker's default sandbox_command); a worker image may ship its own idle command.
    "sandbox_command",
})
# 0.0.72 lane keys that have no 0.1 meaning. A 0.1 spec that carries one is refused, not ignored.
_OSH_V01_REFUSED_EGRESS_KEYS = {
    "proxy_addr": "the OneCLI 18255 hop does not exist on 0.1 (providers replace OneCLI)",
    "broker_addr": "workers never reach the broker on 0.1 (the broker is a cluster Service the "
                   "gateway-agent pod calls)",
    "chain_addr": "the OneCLI chain-dial does not exist on 0.1",
    "ca_bundle": "the OneCLI chain-dial does not exist on 0.1 (OpenShell sets SSL_CERT_FILE itself)",
    "onecli_secret_ids": "OneCLI is replaced by OpenShell providers on 0.1",
}
_OSH_V01_INFERENCE_KEYS = frozenset({
    "provider", "base_url", "api_mode", "model_id", "credential_env", "attribution_tag_prefix",
    "openshell_provider", "profile",
    # An absolute path to the provider profile file; absent, a bundled openshell/profiles/<profile>.yaml.
    "profile_path",
    # The env var the Hermes process reads for api_key (``${env:<hermes_key_env>}``). Default:
    # credential_env (the provider profile's env var, which holds the placeholder inside a
    # sandbox). In the hermes-gateway-agent pod it is whatever env the Deployment injects.
    "hermes_key_env",
    # The output cap every request to this provider carries, rendered as the provider's
    # extra_body.max_tokens (custom-provider request overrides, merged into each request,
    # continuations included). Hermes sends no output cap on this path by itself, so without it
    # the endpoint's own default applies. Default: none (the endpoint decides).
    "max_tokens",
})
# Bounds for egress.inference_provider.max_tokens: a positive output-token count no larger than
# any context window this fleet uses.
_OSH_V01_MAX_TOKENS_RANGE = (1, 1_000_000)
_OSH_V01_DEFAULT_WORKSPACE = "default"
# Hosts a 0.1 render never emits (box lane, removed managed route, Docker-driver host alias).
_OSH_V01_FORBIDDEN_HOSTS = frozenset({
    "inference.local", _DOCKER_BRIDGE_IP, _DOCKER_BRIDGE_HOST, "host.openshell.internal",
})
_OSH_V01_FORBIDDEN_PORTS = frozenset({18255, 18777})
_OSH_V01_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_OSH_V01_WORKSPACE_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_OSH_V01_SANDBOX_MAIN_COMMAND = ("sleep", "infinity")
# Read-only floor added to every 0.1 worker policy: the hermes-worker image installs Hermes and its
# venv under /opt/hermes (on PATH). Landlock denies anything outside the policy, so without it any
# /opt/hermes tool fails; an image layer elsewhere (an nss_wrapper env, a shim) is listed by the spec in
# egress.filesystem_read_only. best_effort skips a path the image does not have.
_OSH_V01_WORKER_FS_READ_ONLY = ("/opt/hermes", "/proc", "/dev/urandom")
# Landlock is allow-list only, and OpenShell adds its proxy baseline
# (ro /proc, /dev/urandom; rw /dev/null) by itself ONLY when the policy has network_policies
# (refs/OpenShell@v0.1.2:crates/openshell-supervisor/src/lib.rs:1404-1429, guarded at :1505; the
# same paths as openshell-policy restrictive_default_policy, lib.rs:985-1000). A provider-only worker
# policy has none, so the floor lists them itself: without rw /dev/null every `>/dev/null` in a tool
# call fails; /proc and /dev/urandom are read by nearly every process. /dev/pts (rw) serves PTY
# sessions (the gateway floor _OSH_F64B_GATEWAY_FS_READ_WRITE has it too).
_OSH_V01_WORKER_FS_READ_WRITE = ("/dev/null", "/dev/pts")
# Optional `egress.package_mirror` gives workers GET-only egress to the pip/uv/npm mirror a
# worker image is configured for (/etc/pip.conf, /etc/uv/uv.toml,
# /usr/local/etc/npmrc). It renders as its own network policy (not worker-egress) so its binaries
# never widen the other rules. The interpreters are the REAL exes in the worker image (binary matching
# uses the resolved exe; npm runs as node).
# `enabled` (bool, default true) is the single on/off switch, so a spec can carry the
# confirmed mirror block OFF (`enabled: false`): it is validated exactly as if on, but renders nothing.
_OSH_V01_PACKAGE_MIRROR_POLICY = "package-mirror"
_OSH_V01_PACKAGE_MIRROR_KEYS = frozenset({"enabled", "host", "port", "paths", "roles", "binaries"})
_OSH_V01_PACKAGE_MIRROR_BINARIES = ("/usr/local/bin/python3*", "/usr/local/bin/uv", "/usr/local/bin/node")
# A mirror path pins at least four literal segments (/<mirror>/api/<pypi|npm>/<repo>), so a rule
# can name one mirror repo but never /<mirror>/api/** (the whole REST API) or every repo.
_OSH_V01_MIRROR_LITERAL_SEGMENTS = 4
_OSH_V01_MIRROR_PATH_RE = re.compile(r"^(/[A-Za-z0-9._~%+-]+){4,}(/[A-Za-z0-9._~%+*-]+)*/?$")
_OPENSHELL_ASSET_DIR = Path(__file__).resolve().parent / "openshell"


def _openshell_asset_module(name: str) -> Any:
    """Load a co-located ``openshell/<name>.py`` asset module by path (the plugin dir name is
    not importable as a package, the same pattern the install-openshell subaction uses)."""
    import importlib.util
    import sys as _sys
    key = f"_nv_coworker_compose_openshell_{name}"
    if key in _sys.modules:
        return _sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, _OPENSHELL_ASSET_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _sys.modules[key] = mod
    return mod


def _load_openshell_provider_profile(profile_id: str, profile_path: Optional[str] = None) -> dict[str, Any]:
    """The OpenShell 0.1 provider profile (the file the operator ``openshell profile import``s):
    ``egress.inference_provider.profile_path`` when the spec names one (an absolute path), else a
    bundled ``openshell/profiles/<id>.yaml``. The render checks the base URL and credential env name
    against it, so the config and the imported profile cannot drift."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", profile_id or ""):
        raise CompositionError(f"invalid OpenShell provider profile id {profile_id!r}")
    if profile_path is not None:
        path = Path(profile_path)
        if not path.is_absolute():
            raise CompositionError(
                f"egress.inference_provider.profile_path must be an absolute path, got {profile_path!r}")
    else:
        path = _OPENSHELL_ASSET_DIR / "profiles" / f"{profile_id}.yaml"
    if not path.is_file():
        raise CompositionError(
            f"no OpenShell provider profile {profile_id!r} (expected {path}); set "
            f"egress.inference_provider.profile_path to the profile file")
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    if not isinstance(data, dict) or data.get("id") != profile_id:
        raise CompositionError(f"provider profile {path} must declare id: {profile_id}")
    return data


def _assert_v01_host_allowed(entry: str, what: str) -> None:
    """The base openshell host guard plus the 0.1 refusals: no lane hop, no inference.local."""
    _assert_openshell_host_allowed(entry)
    host, port = _openshell_hostport(entry)
    canon = _canon_host(host)
    if canon in _OSH_V01_FORBIDDEN_HOSTS or port in _OSH_V01_FORBIDDEN_PORTS:
        raise CompositionError(
            f"{what} {entry!r} is a 0.0.72 lane/managed-inference target with no OpenShell 0.1 "
            f"equivalent (172.17.0.1 / 18255 / 18777 / inference.local / host.openshell.internal)")


def _validate_pullable_image(image: str) -> str:
    """OpenShell 0.1 ``--from`` must be a registry ref the cluster can pull
    (crates/openshell-cli/src/run.rs:1279-1319); a ``localhost/`` tag or bare name is refused."""
    first = image.split("/", 1)[0]
    if ("/" not in image or first in ("localhost", "127.0.0.1")
            or not ("." in first or ":" in first)):
        raise CompositionError(
            f"egress.sandbox_image {image!r} must be a pullable registry ref "
            f"(e.g. registry.example.com/<repo>/hermes-worker:<tag>) under OpenShell 0.1")
    return image


def _validate_openshell_inference_provider_v01(block: Any) -> dict[str, Any]:
    """Validate ``egress.inference_provider`` for an OpenShell 0.1 fleet (5c). Returns the same
    normalized shape the render reads, with ``api_key_value`` = ``${env:<credential_env>}``
    replacing the 0.0.72 rewrite placeholder."""
    if not isinstance(block, dict):
        raise CompositionError(
            f"egress.inference_provider must be a mapping, got {type(block).__name__}")
    if "rewrite_placeholder" in block:
        raise CompositionError(
            "egress.inference_provider.rewrite_placeholder is the 0.0.72 inference.local trigger; "
            "OpenShell 0.1 uses a provider profile, so declare credential_env (the profile's env "
            "var, e.g. PROVIDER_API_KEY) instead")
    unknown = sorted(set(block) - _OSH_V01_INFERENCE_KEYS)
    if unknown:
        raise CompositionError(f"egress.inference_provider has unknown keys {unknown} (openshell_api 0.1)")

    def _req(key: str, default: Optional[str] = None) -> str:
        val = block.get(key, default)
        if not isinstance(val, str) or not val.strip():
            raise CompositionError(
                f"egress.inference_provider.{key} must be a non-empty string, got {val!r}")
        if any(c in val for c in "\n\r\x00"):
            raise CompositionError(
                f"egress.inference_provider.{key} must not contain control characters, got {val!r}")
        return val.strip()

    provider = _req("provider")
    base_url = _req("base_url")
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.hostname:
        raise CompositionError(
            f"egress.inference_provider.base_url must be an https URL with a host, got {base_url!r}")
    if parts.username or parts.password:
        raise CompositionError(
            f"egress.inference_provider.base_url must not embed credentials (userinfo), got {base_url!r}")
    if parts.query or parts.fragment:
        raise CompositionError(
            f"egress.inference_provider.base_url must not carry a query or fragment, got {base_url!r}")
    if parts.path.rstrip("/") != "/v1":
        raise CompositionError(
            f"egress.inference_provider.base_url must carry a /v1 path, got path {parts.path!r}")
    host_port = f"{parts.hostname}:{parts.port or 443}"
    _assert_v01_host_allowed(host_port, "egress.inference_provider.base_url")
    api_mode = _req("api_mode")
    if api_mode not in _OSH_F64B_INFERENCE_API_MODES:
        raise CompositionError(
            f"egress.inference_provider.api_mode {api_mode!r} is not permitted; use one of "
            f"{', '.join(sorted(_OSH_F64B_INFERENCE_API_MODES))} (header-preserving, endpoint-backed)")
    credential_env = _req("credential_env")
    if not _OSH_V01_ENV_NAME_RE.fullmatch(credential_env):
        raise CompositionError(
            f"egress.inference_provider.credential_env {credential_env!r} must be an upper-case env "
            f"var name")
    hermes_key_env = _req("hermes_key_env", credential_env)
    if not _OSH_V01_ENV_NAME_RE.fullmatch(hermes_key_env):
        raise CompositionError(
            f"egress.inference_provider.hermes_key_env {hermes_key_env!r} must be an upper-case env "
            f"var name")
    profile_id = _req("profile")
    profile = _load_openshell_provider_profile(
        profile_id, _req("profile_path") if "profile_path" in block else None)
    endpoints = {(_canon_host(str(ep.get("host", ""))), int(ep.get("port") or 0))
                 for ep in (profile.get("endpoints") or []) if isinstance(ep, dict)}
    if (_canon_host(parts.hostname), parts.port or 443) not in endpoints:
        raise CompositionError(
            f"egress.inference_provider.base_url {base_url!r} is not an endpoint of provider profile "
            f"{profile_id!r}; the proxy withholds the credential off-profile "
            f"(403 credential_endpoint_mismatch)")
    declared_env = {env for cred in (profile.get("credentials") or []) if isinstance(cred, dict)
                    for env in (cred.get("env_vars") or [])}
    if credential_env not in declared_env:
        raise CompositionError(
            f"egress.inference_provider.credential_env {credential_env!r} is not declared by provider "
            f"profile {profile_id!r} (declared: {sorted(declared_env)})")
    openshell_provider = _req("openshell_provider", profile_id)
    _safe_name("provider", openshell_provider)
    max_tokens = block.get("max_tokens")
    if max_tokens is not None:
        lo, hi = _OSH_V01_MAX_TOKENS_RANGE
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not lo <= max_tokens <= hi:
            raise CompositionError(
                f"egress.inference_provider.max_tokens must be an integer from {lo} to {hi}, "
                f"got {max_tokens!r}")
    return {
        "provider": provider,
        "base_url": base_url,
        "api_mode": api_mode,
        "model_id": _req("model_id"),
        "max_tokens": max_tokens,
        "rewrite_placeholder": None,
        "credential_env": credential_env,
        "hermes_key_env": hermes_key_env,
        "api_key_value": "${env:" + hermes_key_env + "}",
        "profile": profile_id,
        "openshell_provider": openshell_provider,
        "attribution_tag_prefix": _req("attribution_tag_prefix"),
    }


def _validate_v01_sandbox_command(value: Any) -> list[str]:
    """``egress.sandbox_command``: the sandbox main process as an argv list. It must be
    long-running (exit 0 leaves the sandbox Completed) and must not be a TCP server (5f)."""
    if (not isinstance(value, list) or not value
            or not all(isinstance(v, str) and v and not any(c in v for c in "\n\r\x00")
                       for v in value)):
        raise CompositionError(
            f"egress.sandbox_command must be a non-empty list of argv strings, got {value!r}")
    if value[0] in ("true", "/bin/true", "/usr/bin/true", ":"):
        raise CompositionError(
            "egress.sandbox_command must be long-running: the trailing command is the sandbox main "
            "process and exit 0 leaves it Completed (docs/how-it-works/sandboxes/overview.mdx:23-33)")
    guard = _openshell_asset_module("legacy_seccomp")
    try:
        guard.assert_command_not_a_tcp_server(list(value))
    except guard.LegacySeccompError as exc:
        raise CompositionError(str(exc)) from None
    return list(value)


def _validate_v01_package_mirror(value: Any, inference_route: str) -> dict[str, Any]:
    """``egress.package_mirror``: GET-only egress to a pip/uv/npm package mirror.

    Shape: ``{enabled?: true, host, port?: 443, paths: [..], roles?: [..], binaries?: [..]}``.
    ``enabled: false`` keeps the block OFF but READY: every other key is validated exactly as
    when on (so flipping the one switch cannot fail the render), and no role gets the rule. Every path must pin a
    literal mirror prefix of at least four segments (``/<mirror>/api/pypi/<repo>/**``), so the
    rule can never widen to the whole host, the whole REST API or every repo on it. The host goes through the same 0.1 guards as every
    other user-authored egress target and may not be the inference provider endpoint (that host
    belongs to the provider-composed layer). ``roles`` absent = every worker role."""
    if not isinstance(value, dict):
        raise CompositionError(f"egress.package_mirror must be a mapping, got {value!r}")
    unknown = sorted(set(value) - _OSH_V01_PACKAGE_MIRROR_KEYS)
    if unknown:
        raise CompositionError(f"egress.package_mirror has unknown keys {unknown}")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise CompositionError(f"egress.package_mirror.enabled must be true or false, got {enabled!r}")
    host = value.get("host")
    if not isinstance(host, str) or not host.strip() or any(c in host for c in "/:@ \t\r\n\x00"):
        raise CompositionError(f"egress.package_mirror.host must be a bare DNS host, got {host!r}")
    host = host.strip()
    port = value.get("port", 443)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise CompositionError(f"egress.package_mirror.port must be 1..65535, got {port!r}")
    entry = f"{host}:{port}"
    _assert_v01_host_allowed(entry, "egress.package_mirror")
    if _openshell_hostport(entry) == _openshell_hostport(inference_route):
        raise CompositionError(
            "egress.package_mirror must not target the inference provider endpoint "
            f"{inference_route!r} (that host is the provider-composed layer's)")
    paths = value.get("paths")
    if not isinstance(paths, list) or not paths:
        raise CompositionError(
            f"egress.package_mirror.paths must be a non-empty list of mirror path globs, got {paths!r}")
    for path in paths:
        if (not isinstance(path, str) or ".." in path.split("/")
                or not _OSH_V01_MIRROR_PATH_RE.fullmatch(path)
                or "*" in "/".join(path.split("/")[:_OSH_V01_MIRROR_LITERAL_SEGMENTS + 1])):
            raise CompositionError(
                f"egress.package_mirror.paths entry {path!r} must be an absolute path glob with a "
                f"literal prefix of at least four segments (e.g. /<mirror>/api/pypi/<repo>/**); "
                f"a host-wide rule is refused")
    if len(set(paths)) != len(paths):
        raise CompositionError("egress.package_mirror.paths has duplicates")
    roles = value.get("roles")
    if roles is not None and (not isinstance(roles, list) or not roles
                              or not all(isinstance(r, str) and r for r in roles)):
        raise CompositionError(f"egress.package_mirror.roles must be a non-empty list of roles, got {roles!r}")
    binaries = (_validate_openshell_binaries(value["binaries"]) if "binaries" in value
                else list(_OSH_V01_PACKAGE_MIRROR_BINARIES))
    return {"enabled": enabled, "host": host, "port": port, "paths": list(paths),
            "roles": list(roles) if roles is not None else None, "binaries": binaries}


def _v01_package_mirror_for(mirror: Optional[dict[str, Any]], role: str) -> Optional[dict[str, Any]]:
    """The validated ``egress.package_mirror`` if it is enabled and applies to ``role`` (absent
    roles = all). ``enabled: false`` applies to no role (OFF but READY)."""
    if (not mirror or not mirror["enabled"]
            or (mirror["roles"] is not None and role not in mirror["roles"])):
        return None
    return mirror


def _validate_openshell_egress_v01(egress: dict[str, Any]) -> dict[str, Any]:
    """Validate an ``openshell_api: "0.1"`` egress block. Strict: a 0.0.72 lane key or any
    unknown key is refused. The returned map has the same keys the legacy render reads, with the
    lane fields empty, so the shared Phase-B code needs only the explicit 0.1 branches."""
    refused = sorted(k for k in egress if k in _OSH_V01_REFUSED_EGRESS_KEYS)
    if refused:
        raise CompositionError(
            "egress (openshell_api 0.1) must not declare "
            + "; ".join(f"{k}: {_OSH_V01_REFUSED_EGRESS_KEYS[k]}" for k in refused))
    unknown = sorted(set(egress) - _OSH_V01_EGRESS_KEYS)
    if unknown:
        raise CompositionError(f"egress has unknown keys {unknown} (openshell_api 0.1)")
    image = egress.get("sandbox_image")
    if not isinstance(image, str) or not image.strip() or any(c in image for c in "\n\r\x00 "):
        raise CompositionError(f"egress.sandbox_image must be a non-empty image ref, got {image!r}")
    image = _validate_pullable_image(image.strip())
    if "inference_provider" not in egress:
        raise CompositionError(
            "egress.inference_provider is required under openshell_api 0.1 (inference.local is "
            "removed; models go through an OpenShell provider profile)")
    inference_provider = _validate_openshell_inference_provider_v01(egress["inference_provider"])
    workspace = egress.get("workspace", _OSH_V01_DEFAULT_WORKSPACE)
    if not isinstance(workspace, str) or not _OSH_V01_WORKSPACE_RE.fullmatch(workspace):
        raise CompositionError(f"egress.workspace must be a DNS-label workspace name, got {workspace!r}")
    read_only = (_validate_openshell_read_only(egress["filesystem_read_only"])
                 if "filesystem_read_only" in egress else None)
    read_write = (_validate_openshell_read_write(egress["filesystem_read_write"])
                  if "filesystem_read_write" in egress else None)
    anonymous_reads = (_validate_openshell_anonymous_reads(egress["anonymous_reads"])
                       if "anonymous_reads" in egress else {})
    for role, targets in anonymous_reads.items():
        for entry in targets:
            _assert_v01_host_allowed(entry, f"egress.anonymous_reads.{role}")
    binaries = (_validate_openshell_binaries(egress["binaries"])
                if "binaries" in egress else None)
    bparts = urlsplit(inference_provider["base_url"])
    route = f"{bparts.hostname}:{bparts.port or 443}"
    if "inference_route" in egress:
        declared = egress["inference_route"]
        if not isinstance(declared, str) or _openshell_hostport(declared) != _openshell_hostport(route):
            raise CompositionError(
                f"egress.inference_route {declared!r} must equal the inference provider endpoint "
                f"{route!r} under openshell_api 0.1 (inference.local is removed; the route is the "
                f"provider profile endpoint)")
    pinned_offline_lane = egress.get("pinned_offline_lane", False)
    if not isinstance(pinned_offline_lane, bool):
        raise CompositionError(
            f"egress.pinned_offline_lane must be true or false, got {pinned_offline_lane!r}")
    sandbox_command = _validate_v01_sandbox_command(
        egress.get("sandbox_command", list(_OSH_V01_SANDBOX_MAIN_COMMAND)))
    package_mirror = (_validate_v01_package_mirror(egress["package_mirror"], route)
                      if "package_mirror" in egress else None)
    return {
        "openshell_api": _OPENSHELL_API_V01,
        "package_mirror": package_mirror,
        "sandbox_command": sandbox_command,
        "workspace": workspace,
        "allow": [],
        "sandbox_image": image,
        "filesystem_read_only": read_only,
        "filesystem_read_write": read_write,
        "anonymous_reads": anonymous_reads,
        "binaries": binaries,
        "raw_hops": [],
        "chain_addr": None,
        "ca_bundle": None,
        "onecli_secret_ids": None,
        "pinned_offline_lane": pinned_offline_lane,
        "inference_provider": inference_provider,
        # The provider-profile endpoint (never rendered into user policy on 0.1); kept so the
        # shared provider-catalog guard still refuses a worker provider that re-adds it.
        "inference_route": route,
        "broker_addr": None,
    }


def _openshell_api(egress: Any) -> str:
    """The spec's OpenShell CLI/API generation: ``"0.0"`` (default, the 0.0.72 box) or ``"0.1"``."""
    if not isinstance(egress, dict):
        return _OPENSHELL_API_LEGACY
    api = egress.get("openshell_api", _OPENSHELL_API_LEGACY)
    if api not in (_OPENSHELL_API_LEGACY, _OPENSHELL_API_V01):
        raise CompositionError(
            f"egress.openshell_api must be {_OPENSHELL_API_LEGACY!r} or {_OPENSHELL_API_V01!r}, got {api!r}")
    return api


def _enforce_openshell_v01_worker_guards(config: dict[str, Any], profile_name: str) -> None:
    """5f: a worker profile of a 0.1 fleet must not open a TCP listener (legacy seccomp mode)."""
    guard = _openshell_asset_module("legacy_seccomp")
    try:
        guard.assert_no_tcp_listeners(config, profile_name)
    except guard.LegacySeccompError as exc:
        raise CompositionError(str(exc)) from None


def _assert_openshell_v01_no_credential_passthrough(
        config: dict[str, Any], profile_name: str,
        providers: list[tuple[str, dict[str, Any]]], inference_envs: list[str]) -> None:
    """5g in the ssh topology: never pass a provider or inference credential NAME through.

    Every 0.1 profile's Hermes runs in the hermes-gateway-agent pod and reaches its worker over
    the builtin ssh backend, which does not apply ``terminal.env_passthrough``
    (``_profile_scoped_passthrough = False``, tools/environments/base.py:635). OpenShell itself
    injects the provider placeholders into every exec/ssh session
    (crates/openshell-sandbox/src/boundary_exec.rs:158-185), so worker tool commands see them
    without help. env_passthrough would only reach LOCAL children in the gateway-agent pod, where
    a same-named variable holds a REAL value. So the render refuses those names rather than
    rendering them (a placeholder passthrough is only meaningful when Hermes itself runs inside
    an OpenShell sandbox; see upstream #4429)."""
    current = _get_dotted(config, "terminal.env_passthrough")
    if not isinstance(current, list):
        return
    for env in inference_envs:
        if env in current:
            raise CompositionError(
                f"{profile_name}: terminal.env_passthrough lists the inference credential "
                f"{env!r}; it must stay scrubbed from tool subprocesses")
    for pname, pspec in providers:
        for env in pspec.get("credential_env") or []:
            if env in current:
                raise CompositionError(
                    f"{profile_name}: terminal.env_passthrough lists provider {pname!r} credential "
                    f"{env!r}. Under openshell_api 0.1 OpenShell injects the placeholder into the "
                    f"worker's ssh/exec sessions itself; passing it through would export the "
                    f"gateway-agent pod's value to local tool children")


def _v01_inference_envs(inference_provider: dict[str, Any]) -> list[str]:
    envs = [inference_provider["credential_env"]]
    if inference_provider.get("hermes_key_env") not in (None, *envs):
        envs.append(inference_provider["hermes_key_env"])
    return envs


def build_provision_plan_v01(data: dict[str, Any], params: dict[str, Any]) -> list[str]:
    """The 0.1 provisioning plan (5e): providers are explicit, the trailing command is the
    long-running main process (``--detach -- <egress.sandbox_command>``, default ``sleep
    infinity``; exit 0 would leave the sandbox
    Completed, docs/how-it-works/sandboxes/overview.mdx:23-33), and teardown is delete (async;
    the executor waits until gone)."""
    fleet_name = _safe_name("project", data.get("project", "fleet"))
    image = shlex.quote(params["sandbox_image"])
    workspace = params["workspace"]
    roster = sorted(_safe_name("type", t) for t in (data.get("types") or {}))
    catalog = _validate_provider_catalog(data)
    command = params.get("sandbox_command") or list(_OSH_V01_SANDBOX_MAIN_COMMAND)
    main = " ".join(shlex.quote(c) for c in command)
    _openshell_asset_module("legacy_seccomp").assert_command_not_a_tcp_server(list(command))
    # Always explicit: without --workspace the CLI falls back to OPENSHELL_WORKSPACE from the
    # caller's env, and the rendered ssh alias (openshell-<name>.<workspace>) would not match.
    ws = f" --workspace {workspace}"
    lines: list[str] = []
    for role in roster:
        provider_opts = "".join(f" --provider {name}"
                                for name, _provider in _type_providers(data, role, catalog))
        lines.append(
            f"openshell{ws} sandbox create --name {_openshell_sandbox_name(fleet_name, role)} "
            f"--from {image} --policy policy-{role}.yaml{provider_opts} --detach -o json -- {main}")
    for role in roster:
        lines.append(f"openshell{ws} sandbox ssh-config {_openshell_sandbox_name(fleet_name, role)}")
    for role in roster:
        lines.append(f"openshell{ws} sandbox delete {_openshell_sandbox_name(fleet_name, role)}")
    return lines


def _validate_openshell_egress(egress: Any) -> dict[str, Any]:
    """Validate the remote-ssh substrate's ``egress`` block into the openshell policy
    parameters. Fail-closed like ``_validate_egress_spec``: a missing/malformed field
    raises ``CompositionError`` rather than emitting a half-formed policy. The BASE ALLOW
    set is {the OneCLI request hop ``proxy_addr``, the inference route ``inference_route``};
    the ssh control path is INBOUND via the proxy socket, not an egress target. The optional
    OpenShell-0.0.72 ``broker_addr`` is appended as a third allow entry when the spec
    declares it (default-absent → the two-endpoint base). A wildcard, the OneCLI control
    plane (…:10256), the OpenShell gateway control plane (host.openshell.internal:8080), and
    the ssh port are refused on every allow entry, broker included. Opted-in providers
    (FLEET-F62.c) add their role-scoped endpoints in ``_openshell_policy_document``, not
    here. The optional ``filesystem_read_only`` (absolute paths, no wildcard / no ``..``) is
    returned for ``filesystem_policy.read_only``, the optional ``filesystem_read_write`` (same
    grammar, never ``/``) for ``filesystem_policy.read_write``, and the optional ``binaries``
    (absolute paths, a ``*`` glob permitted) for the worker-egress binary allow-list; each
    absent → ``None`` (the base v1 policy). The optional ``anonymous_reads`` (role → list of
    ``host:port``) is returned as a role-keyed map, ``{}`` when absent: each target becomes a
    credential-free GET-only endpoint in that role's policy (``_openshell_policy_document``)."""
    if not isinstance(egress, dict):
        raise CompositionError(f"egress must be a mapping, got {type(egress).__name__}")
    if _openshell_api(egress) == _OPENSHELL_API_V01:
        return _validate_openshell_egress_v01(egress)
    return _validate_openshell_egress_v0072(egress)


def _validate_openshell_egress_v0072(egress: dict[str, Any]) -> dict[str, Any]:
    """The OpenShell 0.0.72 half of ``_validate_openshell_egress``."""

    def _req_str(key: str) -> str:
        val = egress.get(key)
        if not isinstance(val, str) or not val.strip():
            raise CompositionError(f"egress.{key} must be a non-empty string, got {val!r}")
        # No newline/CR/NUL: these values are interpolated into the provisioning plan,
        # so a control char could inject an extra command line (defeating the
        # no-container-engine guarantee). The provision plan also shlex-quotes them.
        if any(c in val for c in "\n\r\x00"):
            raise CompositionError(
                f"egress.{key} must not contain control characters, got {val!r}")
        return val.strip()

    inference_route = _req_str("inference_route")
    sandbox_image = _req_str("sandbox_image")
    # OSH-F64.b: egress.inference_provider is the spec-gated trigger for the single-authority
    # posture (§D4). Parse it FIRST — its presence decides whether proxy_addr is required. When
    # present, broker_addr is REQUIRED (the only raw hop that remains) and proxy_addr is
    # accepted-but-dropped from the policy allow-set (§D1 — the 18255 OneCLI tunnel is
    # superseded, so a gated spec need not carry it). Absent it, the legacy OSH-F64 §D7 render
    # is byte-unchanged (back-compat) and proxy_addr stays REQUIRED.
    inference_provider = (_validate_openshell_inference_provider(egress["inference_provider"])
                          if "inference_provider" in egress else None)
    if inference_provider is None:
        proxy_addr = _normalize_proxy_addr(_req_str("proxy_addr"))
    else:
        proxy_addr = (_normalize_proxy_addr(_req_str("proxy_addr"))
                      if "proxy_addr" in egress else None)
    # Append the optional broker BEFORE the refusal loop, so it gets the same wildcard /
    # control-plane (:10256) / inbound-ssh (:22) checks as every other allow entry. proxy_addr
    # is dropped on the gated path (None), so filter it out of the allow set.
    broker_addr = _normalize_proxy_addr(_req_str("broker_addr")) if "broker_addr" in egress else None
    if inference_provider is not None and broker_addr is None:
        raise CompositionError(
            "egress.inference_provider requires egress.broker_addr (the broker 18777 hop is the "
            "only raw tls:skip endpoint under the OSH-F64.b single-authority posture)")
    allow = [a for a in (proxy_addr, inference_route) if a is not None]
    if broker_addr is not None:
        allow.append(broker_addr)
    for entry in allow:
        _assert_openshell_host_allowed(entry)
    # OSH-F64.b single-authority invariants (§D1): the broker is the ONLY raw tls:skip hop and
    # inference is a DISTINCT protocol:rest endpoint. Reject a gated spec that would collapse
    # those — inference_route == broker_addr renders inference as a raw passthrough (the raw
    # branch wins in _openshell_policy_document, losing the four-path enforcement), and
    # broker_addr == the dropped proxy_addr reintroduces the superseded 18255 raw tunnel. The
    # config provider base_url must also be the SAME endpoint the policy allows (reachability).
    if inference_provider is not None:
        def _canon_hp(addr: str) -> tuple[str, int]:
            h, p = _openshell_hostport(addr)
            return _canon_host(h), p
        route_hp = _canon_hp(inference_route)
        broker_hp = _canon_hp(broker_addr)
        if inference_provider["mode"] == "direct" and _is_managed_inference_host(route_hp[0]):
            raise CompositionError(
                f"egress.inference_route {inference_route!r} must not be the managed host "
                f"{_OSH_F64E_MANAGED_HOST} in direct mode: the route is the upstream host:port, "
                f"decided per request by its rendered rules")
        # AC-OSH-F64.b-1: the broker is the ONLY host:port permitted to render as a raw tls:skip
        # passthrough, so pin it to exactly 172.17.0.1:18777 — any other value (the dropped 18255
        # OneCLI hop, or any other port like 18256) would render a raw hop AC-1 forbids. The base
        # host-guard does not catch this (it forbids only control-plane/gateway/wildcard/ssh), and
        # proxy_addr may be omitted (so the proxy==broker check below does not cover it).
        if broker_hp != _OSH_F64B_BROKER_HOP:
            raise CompositionError(
                f"egress.broker_addr {broker_addr!r} must be the lane control-plane broker "
                f"172.17.0.1:18777 under the OSH-F64.b single-authority posture: it is the only "
                f"endpoint that may render as a raw tls:skip passthrough (172.17.0.1:18255 is "
                f"dropped, and no other raw hop is permitted)")
        if route_hp == _OSH_F64B_ONECLI_HOP:
            raise CompositionError(
                f"egress.inference_route {inference_route!r} cannot be the superseded OneCLI 18255 "
                f"hop: inference is a distinct OpenShell protocol:rest endpoint, not the dropped "
                f"OneCLI tunnel")
        if route_hp == broker_hp:
            raise CompositionError(
                f"egress.inference_route {inference_route!r} must differ from egress.broker_addr "
                f"{broker_addr!r}: the broker is the only raw tls:skip hop, so a shared host:port "
                f"would render inference as a raw passthrough, defeating the protocol:rest path "
                f"enforcement")
        if proxy_addr is not None and _canon_hp(proxy_addr) == broker_hp:
            raise CompositionError(
                f"egress.broker_addr {broker_addr!r} must differ from the dropped egress.proxy_addr "
                f"{proxy_addr!r}: reusing the OneCLI 18255 hop as the broker reintroduces the "
                f"superseded raw tunnel")
        bparts = urlsplit(inference_provider["base_url"])
        base_hp = (_canon_host(bparts.hostname or ""), bparts.port or 443)
        if base_hp != route_hp:
            raise CompositionError(
                f"egress.inference_provider.base_url host:port {base_hp[0]}:{base_hp[1]} must equal "
                f"egress.inference_route {route_hp[0]}:{route_hp[1]} — the policy endpoint and the "
                f"model-provider base_url are the same OpenShell inference endpoint")
    # An ABSENT key means the base v1 policy (back-compat); a PRESENT key (incl. an
    # explicit null) is validated and fail-closes if malformed.
    read_only = (_validate_openshell_read_only(egress["filesystem_read_only"])
                 if "filesystem_read_only" in egress else None)
    read_write = (_validate_openshell_read_write(egress["filesystem_read_write"])
                  if "filesystem_read_write" in egress else None)
    anonymous_reads = (_validate_openshell_anonymous_reads(egress["anonymous_reads"])
                       if "anonymous_reads" in egress else {})
    # A worker's anonymous GET endpoint must not re-open what single authority took from workers:
    # the gateway-only inference route, or the dropped OneCLI hop.
    if inference_provider is not None:
        for role, targets in anonymous_reads.items():
            for target in targets:
                if _canon_hp(target) in (route_hp, _OSH_F64B_ONECLI_HOP):
                    raise CompositionError(
                        f"egress.anonymous_reads.{role} target {target!r} is the inference route "
                        f"or the dropped OneCLI 18255 hop; under single-authority inference "
                        f"neither is a worker endpoint")
                if (inference_provider["mode"] == "direct"
                        and _is_managed_inference_host(_openshell_hostport(target)[0])):
                    raise CompositionError(
                        f"egress.anonymous_reads.{role} target {target!r} is the managed host "
                        f"{_OSH_F64E_MANAGED_HOST}, which a direct-mode render never names")
    binaries =(_validate_openshell_binaries(egress["binaries"])
                if "binaries" in egress else None)
    # tls:skip toggle (OpenShell 0.0.72). The raw hops are the OneCLI proxy hops a worker
    # CONNECT-tunnels through: a protocol:rest L7 parser rejects an opaque tunnel (invalid
    # origin-form request-target), so they render as RAW {host, port, tls: skip} passthroughs
    # while inference_route stays a discrete protocol:rest endpoint. The set depends on posture:
    #  - gated (inference_provider present): proxy_addr is DROPPED (not in `allow`), so only the
    #    broker hop remains raw — the single-authority invariant (AC-OSH-F64.b-1);
    #  - legacy §D7 (broker declared, no inference_provider): BOTH proxy_addr and broker_addr
    #    render raw (the OneCLI chain-dial posture);
    #  - no-broker spec: no raw hop — OSH-F63's protocol:rest shape for every endpoint (back-compat).
    raw_hops = ([h for h in (proxy_addr, broker_addr) if h is not None]
                if broker_addr is not None else [])
    # OSH-F64 §D7 chain-dial: two OPTIONAL/defaulted fields that feed the per-coworker
    # secrets.onecli SETTINGS render (podman-onecli proxy_rewrite/ca_bundle), NOT the
    # worker-egress policy endpoints — so they are validated but never appended to `allow`.
    # chain_addr is the loopback onecli-chain the served child dials (DISTINCT from the
    # policy hop proxy_addr); kept verbatim (not normalized) so the child dials it exactly.
    chain_addr = _req_str("chain_addr") if "chain_addr" in egress else "127.0.0.1:18255"
    ca_bundle = _req_str("ca_bundle") if "ca_bundle" in egress else "/etc/osh-lane/ca-bundle.pem"
    onecli_secret_ids = (_validate_openshell_secret_ids(egress["onecli_secret_ids"])
                         if "onecli_secret_ids" in egress else None)
    # The pinned offline lane (sha-pinned offline fork mirror, closed GitHub egress, a local
    # onecli-chain) is what the chain-dial, the firecrawl disable and the install-scan guard
    # exist for, so only a fleet that declares it gets them; any other openshell fleet keeps
    # the base render. Absent means off; a present non-bool (incl. null) fail-closes.
    pinned_offline_lane = egress.get("pinned_offline_lane", False)
    if not isinstance(pinned_offline_lane, bool):
        raise CompositionError(
            f"egress.pinned_offline_lane must be true or false, got {pinned_offline_lane!r}")
    try:
        openshell_trust = _trust.trust_from_spec({"egress": egress})
    except _trust.TrustError as exc:
        raise CompositionError(str(exc)) from None
    return {
        "openshell_trust": openshell_trust,
        "allow": allow,
        "sandbox_image": sandbox_image,
        "filesystem_read_only": read_only,
        "filesystem_read_write": read_write,
        "anonymous_reads": anonymous_reads,
        "binaries": binaries,
        "raw_hops": raw_hops,
        "chain_addr": chain_addr,
        "ca_bundle": ca_bundle,
        "onecli_secret_ids": onecli_secret_ids,
        "pinned_offline_lane": pinned_offline_lane,
        "inference_provider": inference_provider,
        "inference_route": inference_route,
        "broker_addr": broker_addr,
    }


def _validate_openshell_read_only(value: Any) -> list[str]:
    """Validate a PRESENT ``egress.filesystem_read_only`` into the paths the policy's
    ``filesystem_policy.read_only`` admits: a non-empty list of absolute paths, each free
    of control characters, wildcards and ``..`` traversal (write-denied lanes). Called only
    when the key is present — an absent key means the base v1 policy, so a present ``null`` /
    non-list / empty list is malformed and fail-closes."""
    if not isinstance(value, list) or not value:
        raise CompositionError(
            f"egress.filesystem_read_only must be a non-empty list of absolute paths, got {value!r}")
    out: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise CompositionError(
                f"egress.filesystem_read_only entries must be non-empty strings, got {entry!r}")
        # Reject any C0/C1 control char or DEL on the RAW entry (before strip): these paths
        # are written into the policy file the operator materialises, so a control char is
        # malformed input, not a valid lane.
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in entry):
            raise CompositionError(
                f"egress.filesystem_read_only entries must not contain control characters, got {entry!r}")
        path = entry.strip()
        if not path.startswith("/") or "*" in path or ".." in path.split("/"):
            raise CompositionError(
                f"egress.filesystem_read_only entries must be absolute paths without a wildcard "
                f"or '..', got {path!r}")
        out.append(path)
    return out


def _validate_openshell_read_write(value: Any) -> list[str]:
    """Validate a PRESENT ``egress.filesystem_read_write`` into the paths appended to the
    policy's ``filesystem_policy.read_write``: the ``filesystem_read_only`` grammar (non-empty
    list of absolute paths, no control characters, wildcard or ``..``), and never ``/`` — a
    write grant on the root would void the Landlock floor."""
    if not isinstance(value, list) or not value:
        raise CompositionError(
            f"egress.filesystem_read_write must be a non-empty list of absolute paths, got {value!r}")
    out: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise CompositionError(
                f"egress.filesystem_read_write entries must be non-empty strings, got {entry!r}")
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in entry):
            raise CompositionError(
                f"egress.filesystem_read_write entries must not contain control characters, got {entry!r}")
        path = entry.strip()
        if (not path.startswith("/") or "*" in path or ".." in path.split("/")
                or path.rstrip("/") == ""):
            raise CompositionError(
                f"egress.filesystem_read_write entries must be absolute paths other than '/' without "
                f"a wildcard or '..', got {path!r}")
        out.append(path)
    return out


def _validate_openshell_anonymous_reads(value: Any) -> dict[str, list[str]]:
    """Validate a PRESENT ``egress.anonymous_reads`` (role → non-empty list of ``host:port``)
    into the per-role credential-free read targets. Each target is held to the endpoint grammar
    and the forbidden-host guard; ``compose()`` checks that every role is a declared type."""
    if not isinstance(value, dict):
        raise CompositionError(
            f"egress.anonymous_reads must be a mapping of role -> [host:port], got {value!r}")
    out: dict[str, list[str]] = {}
    for role, targets in value.items():
        rname = _safe_name("type", role)
        if (not isinstance(targets, list) or not targets
                or not all(isinstance(t, str) and t.strip() for t in targets)):
            raise CompositionError(
                f"egress.anonymous_reads.{rname} must be a non-empty list of host:port, got {targets!r}")
        hosts = [t.strip() for t in targets]
        for hp in hosts:
            _assert_openshell_host_allowed(hp)
        out[rname] = hosts
    return out


def _validate_openshell_binaries(value: Any) -> list[str]:
    """Validate a PRESENT ``egress.binaries`` into the paths appended to the worker-egress
    ``binaries`` allow-list: a non-empty list of absolute paths, each free of control
    characters and ``..`` traversal. A ``*`` glob IS permitted (``/usr/bin/python3*`` matches
    an interpreter family) — a binary entry is a path glob the sandbox resolves, not an
    egress boundary like a network host or a read-only lane. Called only when the key is
    present; a present ``null`` / non-list / empty list is malformed and fail-closes."""
    if not isinstance(value, list) or not value:
        raise CompositionError(
            f"egress.binaries must be a non-empty list of absolute paths, got {value!r}")
    out: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise CompositionError(
                f"egress.binaries entries must be non-empty strings, got {entry!r}")
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in entry):
            raise CompositionError(
                f"egress.binaries entries must not contain control characters, got {entry!r}")
        path = entry.strip()
        if not path.startswith("/") or ".." in path.split("/"):
            raise CompositionError(
                f"egress.binaries entries must be absolute paths without '..', got {path!r}")
        out.append(path)
    return out


def _validate_openshell_secret_ids(value: Any) -> list[str]:
    """Validate a PRESENT ``egress.onecli_secret_ids`` into a non-empty list of non-empty
    OneCLI secret ids. An empty list is rejected: onboarding an empty grant does
    ``set_secrets([])``, which REVOKES the identity's secret. Opaque ids, not filesystem
    paths, so no absolute-path / glob / ``..`` check."""
    if not isinstance(value, list) or not value:
        raise CompositionError(
            f"egress.onecli_secret_ids must be a non-empty list of OneCLI secret ids, got {value!r}")
    out: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise CompositionError(
                f"egress.onecli_secret_ids entries must be non-empty strings, got {entry!r}")
        if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in entry):
            raise CompositionError(
                f"egress.onecli_secret_ids entries must not contain control characters, got {entry!r}")
        out.append(entry.strip())
    return out


# Keep policy hardening fixed here so spec data drives only the validated additive inputs —
# the base egress allow-list, the OSH-F64 appended read-only lanes / binaries, and the
# FLEET-F62.c opt-in provider endpoints/binaries/methods — never the filesystem, landlock
# or process floor.
_OPENSHELL_POLICY_NETWORK_NAME = "worker-egress"
_OPENSHELL_POLICY_BINARY = "/usr/bin/curl"
_OPENSHELL_POLICY_FS_READ_ONLY = ("/usr", "/bin", "/lib", "/etc")
_OPENSHELL_POLICY_FS_READ_WRITE = ("/tmp",)  # NOSONAR sandbox filesystem-policy constant, no file is created; no-tmp: ok — the OpenShell sandbox's own read-write lane, not Hermes scratch space
# OSH-F64.b (AC-2 "reachable by the model-call process"): the GATEWAY (model-call) sandbox runs
# Hermes itself to issue the inference request, so its filesystem_policy must grant the Hermes
# runtime paths the worker minimal set omits — else the venv interpreter cannot exec and /dev/null
# cannot open. These are GATEWAY-ONLY; workers stay minimal. Read-only wherever write is not
# required; write only for the runtime-mutated nodes.
_OSH_F64B_GATEWAY_FS_READ_ONLY = ("/opt/hermes", "/proc", "/dev/urandom")
_OSH_F64B_GATEWAY_FS_READ_WRITE = ("/sandbox", "/dev/null", "/dev/pts")
_OPENSHELL_POLICY_LANDLOCK = "best_effort"
# The validated egress endpoints (OneCLI hop + inference route, plus the optional broker)
# are POST-driven REST APIs; emit POST so the coworker's real traffic is admitted.
# AC-OSH-F63-5 proves the in-policy POST on-box (a GET-only rule would deny it); AC-2 stays
# verb-agnostic by design.
_OPENSHELL_POLICY_ALLOW_METHOD = "POST"
_OPENSHELL_POLICY_ALLOW_PATH = "/**"


def _openshell_hostport(entry: str) -> tuple[str, int]:
    """Split an allow-list ``host:port`` string into ``(host, int(port))``. Fails
    closed (``CompositionError``) on an empty host, a missing/non-numeric port, or a
    port outside 1..65535 — the endpoint grammar requires a host AND a valid port, so
    a malformed target must raise rather than emit a half endpoint."""
    host, sep, port = entry.rpartition(":")
    if not sep or not host or not port.isdigit() or not (1 <= int(port) <= 65535):
        raise CompositionError(
            f"openshell policy endpoint must be host:port with a port in 1..65535, got {entry!r}")
    return host, int(port)


# OSH-F64 §D7: the eight env names the chain-dial secrets.onecli source FORCES over the
# child's inherited ambient (4 proxy spellings + 4 CA names). A secrets.preserve_existing
# carve-out listing any of them would keep the inherited denied proxy and defeat the fix.
_CHAIN_DIAL_FORCED_VARS = frozenset({
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "HERMES_CA_BUNDLE",
})


def _enforce_openshell_chain_dial(config: dict[str, Any], profile_name: str,
                                  chain_addr: str, ca_bundle: Optional[str]) -> None:
    """Repoint a served coworker's profile-scoped child model turn through the operator
    onecli-chain (OSH-F64 §D7). Written into the RAW per-profile config, since secret
    hydration reads raw config, not the managed overlay; pinned-offline-lane only, per
    served coworker (never the default profile). ``ca_bundle`` None forces no CA: a fleet
    declaring ``egress.openshell_trust`` takes its CA names from that source instead."""
    secrets = config.get("secrets")
    if isinstance(secrets, dict):
        preserved = secrets.get("preserve_existing")
        if isinstance(preserved, (list, tuple)):
            # Trim to match the registry, which strips preserve_existing entries before
            # comparison — else a padded " HTTPS_PROXY " would bypass this guard yet still
            # preserve the inherited denied proxy.
            clash = sorted(v.strip() for v in preserved if isinstance(v, str) and v.strip() in _CHAIN_DIAL_FORCED_VARS)
            if clash:
                raise CompositionError(
                    f"coworker {profile_name!r}: secrets.preserve_existing must not carve out a "
                    f"chain-dial proxy/CA var {clash} — a preserved value wins over "
                    f"secrets.onecli.override_existing, keeping the inherited denied proxy and "
                    f"defeating the OneCLI chain-dial (OSH-F64 §D7)")
    _set_dotted(config, "secrets.onecli.enabled", True)
    _set_dotted(config, "secrets.onecli.override_existing", True)
    _set_dotted(config, "plugins.entries.podman-onecli.settings.proxy_rewrite", chain_addr)
    if ca_bundle is not None:
        _set_dotted(config, "plugins.entries.podman-onecli.settings.ca_bundle", ca_bundle)


def _forbid_bridge_no_proxy(config: dict[str, Any], profile_name: str) -> None:
    """Refuse a top-level NO_PROXY/no_proxy scalar listing the docker bridge (FLEET-F62.e D6):
    the gateway bridges top-level scalars into the env, and a bridge entry makes a client dial
    the hop directly, which the sandbox does not route."""
    for name, entries in _trust.config_bridge_no_proxy(config):
        raise CompositionError(
            f"profile {profile_name!r}: top-level {name} lists docker-bridge entry {entries[0]!r} "
            f"(every bridge hop is reachable only through the sandbox proxy; NO_PROXY must never "
            f"list 172.17.0.1 or host.docker.internal)")


def _validate_openshell_trust_profile(config: dict[str, Any], profile_name: str) -> None:
    """Pre-pass refusals for a profile that will carry ``secrets.openshell_trust`` (D3, D9):
    without nv-coworker-compose the source never registers, and a preserved CA or NO_PROXY
    name outranks the source's override."""
    enabled = _get_dotted(config, "plugins.enabled")
    if not isinstance(enabled, list) or _SELF_PLUGIN not in enabled:
        raise CompositionError(
            f"profile {profile_name!r}: {_trust.SPEC_KEY} needs {_SELF_PLUGIN} in plugins.enabled "
            f"(it registers the {_trust.SOURCE_NAME} secret source)")
    clash = _trust.preserved_trust_names(config.get("secrets"))
    if clash:
        raise CompositionError(
            f"profile {profile_name!r}: secrets.preserve_existing must not carve out {clash} while "
            f"{_trust.SPEC_KEY} is declared — a preserved value outranks the trust source's override")


def _enforce_openshell_trust(config: dict[str, Any], trust: dict[str, Any]) -> None:
    """Render the start-time trust source's config: its section plus first claim in
    ``secrets.sources`` (first claim wins across sources)."""
    _set_dotted(config, f"secrets.{_trust.SOURCE_NAME}", _trust.trust_block(trust))
    _set_dotted(config, "secrets.sources", _trust.with_trust_source(_get_dotted(config, "secrets.sources")))


def _enforce_openshell_secret_sets(config: dict[str, Any], served_profiles: list[str],
                                   secret_ids: list[str]) -> None:
    """Populate the gateway config's ``profile_secret_sets`` onboard grant map, which
    ``onecli-onboard`` reads to grant each served identity. DEFAULT profile only — a served
    coworker's own config does not read this map."""
    settings = (config.setdefault("plugins", {}).setdefault("entries", {})
                .setdefault("podman-onecli", {}).setdefault("settings", {}))
    grants = settings.setdefault("profile_secret_sets", {})
    for profile in served_profiles:
        grants[profile] = list(secret_ids)


def _assert_openshell_host_allowed(entry: str) -> None:
    """Reject an openshell egress target that is a control-plane / gateway / wildcard /
    inbound-ssh host (``CompositionError``). Shared by the base egress allow-set and the
    optional provider endpoints so neither path can smuggle a forbidden host past the
    allow-set. Canonicalise the host first so a case / trailing-dot / IPv6-bracket /
    wildcard variant of a control-plane or gateway host cannot slip past: DNS names are
    case-insensitive, a trailing root dot is equivalent, IPv6 literals arrive bracketed,
    and any '*' is a wildcard the allow-set never permits."""
    host, port = _openshell_hostport(entry)
    canon = host.strip().casefold()
    if len(canon) > 1 and canon.endswith("."):
        canon = canon[:-1]
    if canon.startswith("[") and canon.endswith("]"):
        canon = canon[1:-1]
    if ("*" in canon or canon in _OPENSHELL_FORBIDDEN_HOSTS
            or (canon, port) in _OPENSHELL_FORBIDDEN_HOSTPORTS):
        raise CompositionError(
            f"openshell policy egress target {entry!r} is forbidden (control-plane / "
            f"gateway / wildcard / inbound-ssh host)")


def _provider_str_list(entry: dict[str, Any], pname: str, key: str) -> list[str]:
    """One required provider-catalog field: a non-empty list of non-empty strings."""
    val = entry.get(key)
    if (not isinstance(val, list) or not val
            or not all(isinstance(v, str) and v.strip() for v in val)):
        raise CompositionError(
            f"provider {pname!r}.{key} must be a non-empty list of non-empty strings, "
            f"got {val!r}")
    return [v.strip() for v in val]


def _validate_provider_catalog(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Validate the OPTIONAL top-level ``providers:`` catalog into a name->spec map
    (``{name: {"endpoints", "binaries", "methods"}}``). A provider is extra OpenShell
    egress a worker opts into via its own ``providers: [<name>]`` list: ``endpoints`` are
    host:port allow targets, ``binaries`` the tools the sandbox may run, ``methods`` the
    HTTP verbs those endpoints allow (the write-capable set rendered one rule per verb).

    Absent (or null) ``providers:`` -> ``{}`` — the default-off floor that leaves the
    render byte-identical to a providers-free fleet. Fail-closed on a malformed entry;
    endpoints are held to the same host grammar and forbidden-host guard as the base
    egress allow-set, so a provider cannot reach a control-plane / gateway / wildcard
    target."""
    catalog = data.get("providers")
    if catalog is None:
        return {}
    if not isinstance(catalog, dict):
        raise CompositionError(
            f"providers must be a mapping of name -> spec, got {type(catalog).__name__}")
    resolved: dict[str, dict[str, Any]] = {}
    for name, entry in catalog.items():
        pname = _safe_name("provider", name)
        if not isinstance(entry, dict):
            raise CompositionError(
                f"provider {pname!r} must be a mapping, got {type(entry).__name__}")
        endpoints = _provider_str_list(entry, pname, "endpoints")
        binaries = _provider_str_list(entry, pname, "binaries")
        methods = _provider_str_list(entry, pname, "methods")
        for ep in endpoints:
            _assert_openshell_host_allowed(ep)
        for method in methods:
            if not re.fullmatch(r"[A-Z]+", method):
                raise CompositionError(
                    f"provider {pname!r} method {method!r} must be an uppercase HTTP verb")
        resolved[pname] = {"endpoints": endpoints, "binaries": binaries, "methods": methods}
        # 5g (openshell_api 0.1): the OpenShell provider profile's credential env var
        # NAMES (never values). Optional; absent leaves the entry byte-identical.
        if "credential_env" in entry:
            envs = _provider_str_list(entry, pname, "credential_env")
            for env in envs:
                if not _OSH_V01_ENV_NAME_RE.fullmatch(env):
                    raise CompositionError(
                        f"provider {pname!r} credential_env {env!r} must be an upper-case env var name")
            resolved[pname]["credential_env"] = envs
        # openshell_api 0.1: optional per-profile git credential include for git
        # smart-HTTP through this provider. Absent leaves the entry byte-identical.
        # Validated in compose() after the endpoint guards (_finalize_provider_gitconfigs), so a
        # forbidden endpoint is reported as such first.
        if "gitconfig" in entry:
            resolved[pname]["gitconfig"] = entry["gitconfig"]
    return resolved


# A provider's `gitconfig: <name>` renders skills/nv-gitconfig/gitconfig-<name>
# into every 0.1 profile that opts into the provider. The worker image's /etc/gitconfig [include]s
# /sandbox/.hermes/skills/nv-gitconfig/gitconfig-{github,gitlab}. The credential helper prints
# `username=oauth2` and the provider's credential env var AS READ AT RUN TIME, which inside the
# sandbox holds only an OpenShell placeholder, never the real token; the supervisor proxy
# swaps the real token into the Basic authorization for the provider endpoint only. No value is
# ever written. `github` is reserved for the FLEET-F62.c `gh auth git-credential` file.
_PROVIDER_GITCONFIG_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_PROVIDER_GITCONFIG_USERNAME = "oauth2"


def _finalize_provider_gitconfigs(catalog: dict[str, dict[str, Any]]) -> None:
    """Replace each catalog entry's raw ``gitconfig`` name with its validated render inputs."""
    for pname, spec in catalog.items():
        if "gitconfig" in spec:
            spec["gitconfig"] = _validate_provider_gitconfig(pname, spec)


def _validate_provider_gitconfig(pname: str, spec: dict[str, Any]) -> dict[str, str]:
    """``{"name", "host", "env"}`` for a provider's ``gitconfig`` key. Fail closed unless the
    provider has exactly one https (:443) endpoint and exactly one credential env name."""
    name = spec.get("gitconfig")
    if not isinstance(name, str) or not _PROVIDER_GITCONFIG_NAME_RE.fullmatch(name) or name == "github":
        raise CompositionError(
            f"provider {pname!r}.gitconfig must be a short lower-case name other than 'github' "
            f"(renders skills/nv-gitconfig/gitconfig-<name>), got {name!r}")
    envs = spec.get("credential_env") or []
    if len(envs) != 1:
        raise CompositionError(
            f"provider {pname!r}.gitconfig needs exactly one credential_env name (the placeholder "
            f"the git credential helper prints), got {envs!r}")
    if len(spec["endpoints"]) != 1:
        raise CompositionError(
            f"provider {pname!r}.gitconfig needs exactly one endpoint (the git smart-HTTP host), "
            f"got {spec['endpoints']!r}")
    host, port = _openshell_hostport(spec["endpoints"][0])
    if port != 443 or not re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", host.casefold()):
        raise CompositionError(
            f"provider {pname!r}.gitconfig needs an https DNS endpoint host:443, got "
            f"{spec['endpoints'][0]!r}")
    return {"name": name, "host": host.casefold(), "env": envs[0]}


def _provider_gitconfig_text(pname: str, gc: dict[str, str]) -> str:
    """The rendered gitconfig-<name> body: a credential section for the provider's git host."""
    host, env = gc["host"], gc["env"]
    return (
        f"# Per-profile git credential section for {host} (provider {pname}), rendered by\n"
        "# nv-coworker-compose. The hermes-worker image's /etc/gitconfig [include]s\n"
        "# it from /sandbox/.hermes/skills/nv-gitconfig/. No secret: the helper prints the OpenShell\n"
        f"# placeholder held in ${env} at run time, and the sandbox proxy swaps the real token into the\n"
        f"# Basic authorization header for {host} only.\n"
        f'[credential "https://{host}"]\n'
        "\thelper =\n"
        f'\thelper = "!f() {{ test \\"$1\\" = get || exit 0; echo username={_PROVIDER_GITCONFIG_USERNAME}; '
        f'echo \\"password=${{{env}:?{pname} provider not attached}}\\"; }}; f"\n'
        "\tuseHttpPath = false\n"
    )


def _render_provider_gitconfigs(pdir: Path, providers: list[tuple[str, dict[str, Any]]]) -> None:
    """Write skills/nv-gitconfig/gitconfig-<name> for each opted-in provider that declares one."""
    for pname, pspec in providers or []:
        gc = pspec.get("gitconfig")
        if not gc:
            continue
        target = pdir / "skills" / "nv-gitconfig" / f"gitconfig-{gc['name']}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_provider_gitconfig_text(pname, gc), encoding="utf-8")


def _type_providers(
    data: dict[str, Any], tname: str, catalog: dict[str, dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    """Resolve one type's opt-in ``providers: [<name>]`` list against the validated
    catalog, in declared order (deduped) — ``[(name, spec)]``, or ``[]`` when the type
    declares none. ``_resolve_type`` does not carry the per-type ``providers`` key, so it
    is read from the raw spec here. Fail-closed on a non-list value or an unknown name."""
    tinfo = (data.get("types") or {}).get(tname) or {}
    names = tinfo.get("providers")
    if names is None:
        return []
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise CompositionError(
            f"{tname}: providers must be a list of provider names, got {names!r}")
    resolved: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for n in names:
        pname = _safe_name("provider", n)
        if pname not in catalog:
            raise CompositionError(
                f"{tname}: unknown provider {pname!r} (not declared in the top-level "
                f"providers: catalog)")
        if pname in seen:
            continue
        seen.add(pname)
        resolved.append((pname, catalog[pname]))
    return resolved


def _refuse_worker_credential_provider(
    providers_by_type: dict[str, list[tuple[str, dict[str, Any]]]],
    inference_provider: Optional[dict[str, Any]],
) -> None:
    """OSH-F64.e §D1/§D4: in direct mode only the gateway sandbox may hold the inference
    credential, so a worker type opting into ``credential_provider`` fails closed — the plan would
    otherwise give that worker the attached credential. Nor may an opted-in provider endpoint name
    the managed host: a direct-mode render never names it (E4)."""
    if not inference_provider or inference_provider.get("mode") != "direct":
        return
    cred = inference_provider["credential_provider"]
    for tname, provs in providers_by_type.items():
        if any(pname == cred for pname, _spec in provs):
            raise CompositionError(
                f"{tname}: provider {cred!r} is the direct-mode inference credential provider; "
                f"it attaches to the gateway sandbox only, never to a worker")
        for pname, pspec in provs:
            for ep in pspec.get("endpoints") or []:
                if _is_managed_inference_host(_openshell_hostport(ep)[0]):
                    raise CompositionError(
                        f"{tname}: provider {pname!r} endpoint {ep!r} is the managed host "
                        f"{_OSH_F64E_MANAGED_HOST}, which a direct-mode render never names")


def _refuse_gateway_type_collision(type_names: Iterable[str],
                                   inference_provider: Optional[dict[str, Any]],
                                   fleet_name: str) -> None:
    """OSH-F64.e §D4: direct mode provisions the gateway sandbox as ``<fleet>-gw``, so a coworker
    type named ``gw`` would share its sandbox name. Managed mode creates no gateway sandbox."""
    if not inference_provider or inference_provider.get("mode") != "direct":
        return
    if "gw" in type_names:
        raise CompositionError(
            f"type name 'gw' collides with the direct-mode gateway sandbox "
            f"{_openshell_sandbox_name(fleet_name, 'gw')}")


def _enforce_openshell_inference_provider(config: dict[str, Any], profile_name: str,
                                          inference_provider: dict[str, Any],
                                          model_id: Optional[str] = None) -> None:
    """Render a served coworker's single-authority inference model-provider config
    (OSH-F64.b §D3), REPLACING the OSH-F64 §D7 OneCLI chain-dial for the openshell path.
    The provider carries the OpenShell endpoint ``base_url`` (with the ``/v1`` path so the
    OpenAI SDK's ``{base_url}/chat/completions`` reaches the policy-allowed path), the FIXED
    routing-trigger ``api_key`` placeholder (identical across profiles — it fires the
    OpenShell L7 credential rewrite, which reads the real key OpenShell-side, never in the
    sandbox), and a per-request ``X-Hermes-Profile`` attribution header. A distinct
    per-profile ``attribution_tag`` is written at config top level as the hermetic artifact
    (AC-OSH-F64.b-4) — a dedicated field, never the credential slot.

    ``model_id`` is the role's own main model (``types.<role>.model.default``); ``None`` keeps the
    fleet's ``inference_provider.model_id``. Only the model name varies: the provider, endpoint
    and placeholder key stay single-authority."""
    provider = inference_provider["provider"]
    model_id = model_id or inference_provider["model_id"]
    tag = f"{inference_provider['attribution_tag_prefix']}-{profile_name}"
    existing = config.get("providers")
    if existing is not None and not isinstance(existing, dict):
        raise CompositionError(
            f"coworker {profile_name!r}: providers must be a mapping to render the OpenShell "
            f"inference provider, got {type(existing).__name__}")
    # A fresh provider map prevents inherited credentials from entering the sandbox. The legacy
    # `custom_providers` list precedes `providers` in the compatibility resolver
    # (get_compatible_custom_providers, config.py:1889-1897), so a same-URL entry can displace the
    # attribution header with its own credential; inherited `model.*` route/auth fields can leak a
    # credential independently. The placeholder api_key is the only key that reaches the request —
    # the real credential is rewritten in OpenShell-side, never rendered.
    config["providers"] = {
        provider: {
            "base_url": inference_provider["base_url"],
            "api_mode": inference_provider["api_mode"],
            "api_key": inference_provider.get("api_key_value") or inference_provider["api_key"],
            "default_model": model_id,
            # X-Hermes-Profile is the per-profile attribution carrier: both profile children share
            # the one gateway sandbox, so a per-request header distinguishes them; it survives
            # because the validated api_mode keeps custom-provider extra_headers (run_agent.py:6437).
            "extra_headers": {_OSH_F64B_PROFILE_HEADER: tag},
        }
    }
    # The validated output cap (0.1 spec), carried on every request as a body field.
    if inference_provider.get("max_tokens"):
        config["providers"][provider]["extra_body"] = {"max_tokens": inference_provider["max_tokens"]}
    for field in ("api_key", "api", "api_base", "base_url", "api_mode",
                  "key_env", "api_key_env", "default_headers", "extra_headers"):
        _pop_dotted(config, f"model.{field}")
    config.pop("custom_providers", None)
    # Root-level route keys are promoted into the model at load: _normalize_root_model_keys
    # (config.py:3152, applied :4042) copies a root `base_url`/`api_base` into `model.base_url` as a
    # fallback. Pop them (and a stray root `provider`) so no non-single-authority route survives
    # beside the fresh provider block; the authoritative `model.provider` is set below.
    for field in ("provider", "base_url", "api_base"):
        config.pop(field, None)
    # A `delegation` block is a SECOND provider route: delegate_task is a core tool (toolsets.py:70) and
    # the release `_resolve_delegation_credentials` (delegate_tool.py:4712-4716) returns an inherited
    # delegation.api_key as the subagent key, while request_overrides can add per-request headers
    # (delegate_tool.py:4725). Drop the route/auth sub-keys so the child inherits the parent
    # single-authority route (delegate_tool.py:4705-4707); keep delegation.model and the limits.
    delegation = config.get("delegation")
    if isinstance(delegation, dict):
        for field in ("provider", "base_url", "api_key", "api_mode"):
            delegation.pop(field, None)
        # The explicit overrides merge OVER the inherited route (_merge_request_overrides,
        # delegate_tool.py:4654-4666), so only their route/auth/header keys and the
        # extra_body.provider routing hint can leave single authority; the rest stays.
        overrides = delegation.get("request_overrides")
        if isinstance(overrides, dict):
            for field in _OSH_F64E_OVERRIDE_ROUTE_KEYS:
                overrides.pop(field, None)
            extra_body = overrides.get("extra_body")
            if isinstance(extra_body, dict):
                extra_body.pop("provider", None)
                if not extra_body:
                    overrides.pop("extra_body")
        if not isinstance(overrides, dict) or not overrides:
            delegation.pop("request_overrides", None)
    # A fallback chain activates on a primary failure (run_agent.py:7126) and each entry may name
    # its OWN provider and carry an inline credential — a second provider off the single-authority
    # endpoint, and a key the placeholder-only invariant forbids. Drop both; the single-authority
    # endpoint has no sanctioned fallback.
    for field in ("fallback_model", "fallback_providers"):
        config.pop(field, None)
    # Auxiliary tasks (vision, compression, …) resolve their own provider: a task pinned to a
    # non-auto `provider`/`base_url`/`api_mode` or a `fallback_chain` calls off-route, and an inline
    # `api_key`/`key_env`/`api_key_env` on it is another credential route (auxiliary_client.py
    # :8356-8368, :5247). Strip those so every task falls back to `auto`, which rides the main
    # single-authority provider (auxiliary_client.py resolution step 1); a bare `model` name is
    # kept — under `auto` it just names the model on the single-authority endpoint.
    aux = config.get("auxiliary")
    if isinstance(aux, dict):
        for task_name, task_cfg in list(aux.items()):
            if not isinstance(task_cfg, dict):
                continue
            for field in ("provider", "base_url", "api_mode", "api_key", "key_env",
                          "api_key_env", "fallback_chain"):
                task_cfg.pop(field, None)
            if not task_cfg:
                del aux[task_name]
    # The single-authority posture also neutralizes any inherited §D7 OneCLI chain-dial state a
    # spine may carry (AC-3): podman-onecli is inert here, so drop its enablement and settings and
    # the secrets.onecli block, else a spine that kept them would re-arm the superseded tunnel on a
    # gated fleet. The ungated/legacy path never calls this function, so its OneCLI render stands.
    _pop_dotted(config, "secrets.onecli")
    _pop_dotted(config, "plugins.entries.podman-onecli")
    enabled = _get_dotted(config, "plugins.enabled")
    if isinstance(enabled, list) and "podman-onecli" in enabled:
        _set_dotted(config, "plugins.enabled", [n for n in enabled if n != "podman-onecli"])
    _set_dotted(config, "model.provider", provider)
    _set_dotted(config, "model.default", model_id)
    config["attribution_tag"] = tag


def _openshell_policy_document(
    allow: list[str],
    providers: Optional[list[tuple[str, dict[str, Any]]]] = None,
    filesystem_read_only: Optional[list[str]] = None,
    binaries: Optional[list[str]] = None,
    raw_hops: Optional[list[str]] = None,
    rest_overrides: Optional[dict[str, dict[str, Any]]] = None,
    extra_read_only: Optional[list[str]] = None,
    extra_read_write: Optional[list[str]] = None,
    anonymous_reads: Optional[list[str]] = None,
    package_mirror: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build one profile's OpenShell policy document in the accepted five-section grammar
    from the validated egress targets (§D1.3), plus any opted-in provider
    endpoints/binaries/methods (FLEET-F62.c). The base document carries one endpoint per
    ``allow`` target (broker, when declared, is already a third entry), the inherited
    ``/usr/bin/curl`` worker-egress binary and the base read-only lanes; the optional OSH-F64
    ``filesystem_read_only`` lanes are APPENDED to ``filesystem_policy.read_only`` and the
    optional ``binaries`` to ``network_policies.worker-egress.binaries``.

    ``raw_hops`` (host:port) are the OneCLI proxy hops the worker CONNECT-tunnels through when
    it dials OneCLI as an HTTPS proxy (OpenShell 0.0.72); each renders as a RAW passthrough
    endpoint ``{host, port, tls: skip}`` with NO ``protocol``/``enforcement``/``rules`` — a
    ``protocol: rest`` L7 parser would reject the nested CONNECT. Every other allow target
    (e.g. the inference route) stays a ``protocol: rest``/``enforcement: enforce`` HTTP-API
    endpoint. Empty ``raw_hops`` → every endpoint keeps the ``protocol: rest`` shape (the
    OSH-F63 back-compat contract).

    ``anonymous_reads`` (host:port) are credential-free read-only egress targets: each renders
    as a ``protocol: rest`` endpoint with one GET rule and no binary change (the base
    ``/usr/bin/curl`` is the reader). Empty leaves the document as is.

    ``package_mirror`` (0.1) adds a separate ``package-mirror`` network policy:
    one GET-only ``protocol: rest`` / ``enforce`` endpoint on the mirror host whose rules are the
    declared path globs, with its own binaries (the worker's python/uv/node). Absent leaves the
    document as is.

    Absent both ``providers`` and the OSH-F64 extras the document is byte-identical to the
    base two-endpoint POST-only policy."""
    raw = {_openshell_hostport(entry) for entry in (raw_hops or [])}
    overrides = {_openshell_hostport(hp): spec for hp, spec in (rest_overrides or {}).items()}
    # Endpoint hosts are the egress boundary; emit one per validated allow target — raw
    # tls:skip for a CONNECT-tunnelled proxy hop (OSH-F64), protocol:rest for an HTTP-API
    # endpoint.
    endpoints = []
    for host, port in (_openshell_hostport(entry) for entry in allow):
        if (host, port) in raw:
            endpoints.append({"host": host, "port": port, "tls": "skip"})
        elif (host, port) in overrides:
            spec = overrides[(host, port)]
            # OSH-F64.b: the inference endpoint carries ONLY the APF contract — the tightened
            # method+path allow-set, protocol:rest / enforce, no raw tls:skip. No credential field
            # is emitted: the pinned OpenShell CLI rejects `provider` / `credential` /
            # `credential_rewrite` as unknown endpoint fields, and the proxy rewrites on the
            # placeholder bearer at request time, so no on-endpoint marker is needed. The provider
            # is declared config-side in `providers.compatible-endpoint` (§D3), not here.
            endpoints.append({
                "host": host,
                "port": port,
                "protocol": "rest",
                "enforcement": "enforce",
                "rules": [dict(rule) for rule in spec["rules"]],
            })
        else:
            endpoints.append({
                "host": host,
                "port": port,
                "protocol": "rest",
                "enforcement": "enforce",
                "rules": [{"allow": {"method": _OPENSHELL_POLICY_ALLOW_METHOD,
                                     "path": _OPENSHELL_POLICY_ALLOW_PATH}}],
            })
    # Base worker-egress binary plus the optional OSH-F64 egress.binaries (a path glob the
    # sandbox resolves, not an egress boundary).
    binary_records = [{"path": p} for p in (_OPENSHELL_POLICY_BINARY, *(binaries or []))]
    # Opt-in provider egress joins the SAME worker-egress network policy: each provider
    # endpoint becomes another enforced record, and its binaries union onto the binary
    # allow-list. The grammar's rule method is scalar, so a provider's verb set renders as
    # one allow-rule per method (not a method list).
    for _name, provider in (providers or []):
        for host, port in (_openshell_hostport(ep) for ep in provider["endpoints"]):
            endpoints.append({
                "host": host,
                "port": port,
                "protocol": "rest",
                "enforcement": "enforce",
                "rules": [{"allow": {"method": method, "path": _OPENSHELL_POLICY_ALLOW_PATH}}
                          for method in provider["methods"]],
            })
        for binary in provider["binaries"]:
            record = {"path": binary}
            if record not in binary_records:
                binary_records.append(record)
    for entry in anonymous_reads or []:
        _assert_openshell_host_allowed(entry)
        host, port = _openshell_hostport(entry)
        endpoints.append({
            "host": host,
            "port": port,
            "protocol": "rest",
            "enforcement": "enforce",
            "rules": [{"allow": {"method": "GET", "path": _OPENSHELL_POLICY_ALLOW_PATH}}],
        })
    document = {
        "version": 1,
        "filesystem_policy": {
            "include_workdir": True,
            "read_only": [*_OPENSHELL_POLICY_FS_READ_ONLY, *(filesystem_read_only or []),
                          *(extra_read_only or [])],
            "read_write": [*_OPENSHELL_POLICY_FS_READ_WRITE, *(extra_read_write or [])],
        },
        "landlock": {"compatibility": _OPENSHELL_POLICY_LANDLOCK},
        "process": {"run_as_user": _OPENSHELL_SSH_USER, "run_as_group": _OPENSHELL_SSH_USER},
        "network_policies": {
            _OPENSHELL_POLICY_NETWORK_NAME: {
                "name": _OPENSHELL_POLICY_NETWORK_NAME,
                "binaries": binary_records,
                "endpoints": endpoints,
            }
        },
    }
    # 0.1: a worker whose egress comes only from attached provider profiles has no user
    # endpoint; omit the empty rule instead of shipping an inert one. The 0.0.72 render always
    # has at least one allow target, so its output is unchanged.
    if not endpoints:
        del document["network_policies"]
    if package_mirror:
        document.setdefault("network_policies", {})[_OSH_V01_PACKAGE_MIRROR_POLICY] = {
            "name": _OSH_V01_PACKAGE_MIRROR_POLICY,
            "binaries": [{"path": b} for b in package_mirror["binaries"]],
            "endpoints": [{
                "host": package_mirror["host"],
                "port": package_mirror["port"],
                "protocol": "rest",
                "enforcement": "enforce",
                "rules": [{"allow": {"method": "GET", "path": p}} for p in package_mirror["paths"]],
            }],
        }
    return document


def _enforce_openshell_policy(
    pdir: Path,
    profile_name: str,
    allow: list[str],
    providers: Optional[list[tuple[str, dict[str, Any]]]] = None,
    filesystem_read_only: Optional[list[str]] = None,
    binaries: Optional[list[str]] = None,
    raw_hops: Optional[list[str]] = None,
    rest_overrides: Optional[dict[str, dict[str, Any]]] = None,
    extra_read_only: Optional[list[str]] = None,
    extra_read_write: Optional[list[str]] = None,
    anonymous_reads: Optional[list[str]] = None,
    package_mirror: Optional[dict[str, Any]] = None,
) -> None:
    """Write one coworker's per-profile ``openshell policy`` file
    (``policy-<profile>.yaml``) beside its ``config.yaml`` — the five-section
    OpenShell grammar whose ``network_policies`` carry the base egress allow-set plus
    any opted-in provider endpoints/binaries/methods (FLEET-F62.c); the optional OSH-F64
    ``filesystem_read_only`` lanes and ``binaries`` are appended to the base
    ``filesystem_policy.read_only`` / worker-egress binary list, and the ``raw_hops`` proxy
    endpoints render as raw ``tls: skip`` passthroughs (the operator materialises the on-box
    ``openshell policy`` from it at provisioning).

    The policy file is also added to the distribution manifest's ``distribution_owned``
    so ``install_distribution`` carries it into the installed profile rather than
    dropping it. ``config.yaml`` (and thus ``distribution.yaml``) were already written
    by ``_render_coworker`` before this runs."""
    policy_name = f"policy-{profile_name}.yaml"
    _write_yaml(pdir / policy_name,
                _openshell_policy_document(allow, providers, filesystem_read_only,
                                           binaries, raw_hops, rest_overrides,
                                           extra_read_only, extra_read_write,
                                           anonymous_reads, package_mirror))
    dist_path = pdir / "distribution.yaml"
    dist = yaml.safe_load(dist_path.read_text(encoding="utf-8-sig")) or {}
    owned = dist.get("distribution_owned")
    if isinstance(owned, list) and policy_name not in owned:
        owned.append(policy_name)
        _write_yaml(dist_path, dist)


# The per-profile git config rides the profile's own skills/ tree, which the ssh terminal
# backend syncs into the worker's ~/.hermes/skills for the ACTIVE profile on every sync.
# terminal.credential_files would not do: that list is cached per process, and the multiplexed
# gateway switches profile homes inside one process.
# No SKILL.md beside it, so skill discovery never lists it. The worker image's system gitconfig
# includes the synced path (Dockerfile.worker), and git ignores a missing include target, so a
# worker without this file is unaffected.
_OPENSHELL_GITCONFIG_REL = Path("skills") / "nv-gitconfig" / "gitconfig-github"
# The helper list is reset first so no inherited helper answers for the host; the GitHub CLI's
# git-credential mode then serves the provider-managed session credential (no value in the file).
_OPENSHELL_GITCONFIG = (
    '[credential "https://github.com"]\n'
    "\thelper =\n"
    "\thelper = !/usr/bin/gh auth git-credential\n"
)


def _render_openshell_gitconfig(pdir: Path) -> None:
    target = pdir / _OPENSHELL_GITCONFIG_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_OPENSHELL_GITCONFIG, encoding="utf-8")


def build_provision_plan(data: dict[str, Any], descriptor: _SubstrateDescriptor) -> list[str]:
    """Build the deterministic ``openshell`` provisioning plan for a remote-ssh fleet:
    per coworker profile, a sandbox-create line (carrying one ``--provider <name>`` per
    provider the role opts into, bound at create) + an ssh-config line, then the
    teardown (sandbox-delete). Returns ``[]`` for any non-remote-ssh
    substrate (only openshell has a plan). Computed from spec DATA only (roster, fleet
    name, pinned image) so it is byte-stable across runs — no ``--out`` path appears,
    and no container engine (podman/docker) is invoked."""
    if descriptor.kind != "remote_ssh":
        return []
    if _openshell_api(data.get("egress")) == _OPENSHELL_API_V01:
        return build_provision_plan_v01(data, _validate_openshell_egress(data.get("egress") or {}))
    fleet_name = _safe_name("project", data.get("project", "fleet"))
    # shlex-quote the spec-supplied image so a metachar cannot alter the plan (the
    # egress validator already refuses control chars). fleet/role names are
    # _safe_name-validated, so they carry no shell metachars.
    openshell_params = _validate_openshell_egress(data.get("egress") or {})
    image = shlex.quote(openshell_params["sandbox_image"])
    roster = sorted(_safe_name("type", t) for t in (data.get("types") or {}))
    catalog = _validate_provider_catalog(data)
    inference_provider = openshell_params["inference_provider"]
    _refuse_worker_credential_provider(
        {role: _type_providers(data, role, catalog) for role in roster}, inference_provider)
    lines: list[str] = []
    # OSH-F64.e §D4: a direct-mode gateway sandbox gets the inference credential provider at
    # CREATE — legacy attachment is fixed at creation, and runtime attach needs providers-v2,
    # which the lane keeps off. Managed mode emits no gateway line (that sandbox is hand-made).
    _refuse_gateway_type_collision(roster, inference_provider, fleet_name)
    if inference_provider is not None and inference_provider["mode"] == "direct":
        lines.append(
            f"openshell sandbox create --name {_openshell_sandbox_name(fleet_name, 'gw')} "
            f"--from {shlex.quote(inference_provider['gateway_image'])} "
            f"--policy policy-gateway.yaml --provider {inference_provider['credential_provider']}")
    # `--policy` names the BARE `policy-<role>.yaml` (each profile's distribution ships
    # that file; the operator materialises it at that name before running the plan). The
    # create `--name` is the BARE sandbox name `<fleet>-<role>`; the profile's rendered
    # `terminal.ssh_host` is the distinct ssh-config alias `openshell-<fleet>-<role>` that
    # resolves to it — the two are deliberately different strings. ssh-config / delete
    # target that same bare name, so the plan joins to the render per profile. All setup
    # lines (create, ssh-config) precede all teardown lines (delete). No `openshell
    # policy` verb appears: `sandbox create --policy` binds+enforces the policy inline
    # (so `policy set` is redundant) and the broker has no `policy delete` verb.
    # Providers bind at create (OpenShell 0.0.72 attaches a provider only at create, and an ssh
    # ControlMaster opened before a later attach may never see it). A providers-free role's
    # line carries no --provider, so a providers-free fleet's plan stays byte-identical.
    for role in roster:
        provider_opts = "".join(f" --provider {name}"
                                for name, _provider in _type_providers(data, role, catalog))
        lines.append(
            f"openshell sandbox create --name {_openshell_sandbox_name(fleet_name, role)} "
            f"--from {image} --policy policy-{role}.yaml{provider_opts}")
    for role in roster:
        lines.append(f"openshell sandbox ssh-config {_openshell_sandbox_name(fleet_name, role)}")
    for role in roster:
        lines.append(f"openshell sandbox delete {_openshell_sandbox_name(fleet_name, role)}")
    return lines


# Container path the shared-learnings clone is mounted at (MEM-F43). Kept OUTSIDE
# /workspace because tools/environments/docker.py matches ":/workspace" as a
# substring, so any ":/workspace..." mount would suppress the coworker's auto
# cwd->/workspace bind.
WIKI_MOUNT = "/mnt/shared-learnings"


def _enforce_shared_learnings(config: dict[str, Any], clone: str, is_orchestrator: bool) -> None:
    """Surface the fleet's shared-learnings clone into a coworker profile (MEM-F43).

    Three edits, each idempotent: add ``<clone>/skills`` to ``skills.external_dirs``
    (host path — external-dir discovery runs host-side) and ``WIKI_PATH`` to
    ``terminal.env_passthrough`` (so the per-profile sandbox forwards it), both
    preserving any pre-existing entries; and mount the clone ROOT into the sandbox
    via ``terminal.docker_volumes`` — read-write for the orchestrator (which builds
    the wiki), read-only for every other coworker (defence-in-depth). The mount is
    access-mode-sensitive, so any inherited clone mount (rw or ro) is dropped before
    the single role-appropriate form is appended — an inherited rw form must never
    survive onto a worker."""
    _ensure_list_member(config, "skills.external_dirs", f"{clone}/skills")
    _ensure_list_member(config, "terminal.env_passthrough", "WIKI_PATH")

    rw_mount = f"{clone}:{WIKI_MOUNT}"
    ro_mount = f"{rw_mount}:ro"
    desired = rw_mount if is_orchestrator else ro_mount
    current = _get_dotted(config, "terminal.docker_volumes")
    volumes = [
        entry for entry in (current if isinstance(current, list) else [])
        if not (isinstance(entry, str) and entry.strip() in {rw_mount, ro_mount})
    ]
    volumes.append(desired)
    _set_dotted(config, "terminal.docker_volumes", volumes)


def _reject_malformed_terminal(config: dict[str, Any], profile_name: str) -> None:
    """Fail closed on a non-mapping ``terminal`` or a non-list ``terminal.docker_volumes``.

    Runs in the Phase-A pre-pass BEFORE any enforcer normalizes those values:
    ``_enforce_session_driver`` would replace a scalar ``terminal`` via ``_set_dotted``,
    and ``_enforce_shared_learnings`` coerces a non-list ``docker_volumes`` to ``[]`` —
    either of which would mask malformed spec input from the mount-composition check,
    so the shape is validated on the raw resolved value first."""
    terminal = config.get("terminal")
    if terminal is None:
        return
    if not isinstance(terminal, dict):
        raise CompositionError(
            f"{profile_name}: terminal must be a mapping; got {type(terminal).__name__}"
        )
    if "docker_volumes" in terminal and not isinstance(terminal["docker_volumes"], list):
        raise CompositionError(
            f"{profile_name}: terminal.docker_volumes must be a list; "
            f"got {type(terminal['docker_volumes']).__name__}"
        )


def _require_abs_mount_path(value: Any, label: str, profile_name: str) -> Path:
    """Validate a spec-declared mount host path before it is interpolated into a
    ``host:container:mode`` volume string. It must be a non-blank string, contain
    no ``:`` (which would smuggle extra colon-delimited fields such as a
    ``:/workspace`` destination), be absolute, and carry no ``..`` component. The
    content type-check runs before any use, so a non-string YAML value raises
    ``CompositionError`` rather than a raw ``TypeError``."""
    if not isinstance(value, str) or not value.strip():
        raise CompositionError(
            f"{profile_name}: {label} must be a non-empty path string; got {value!r}"
        )
    if ":" in value:
        raise CompositionError(f"{profile_name}: {label} must not contain ':'; got {value!r}")
    path = Path(value)
    if not path.is_absolute():
        raise CompositionError(f"{profile_name}: {label} must be an absolute path; got {value!r}")
    if value.startswith("//"):
        # POSIX preserves exactly two leading slashes, so "//workspace" evades the
        # `.startswith("/workspace")` and `:/workspace` substring guards below while
        # resolve() still collapses it to "/workspace". Require a canonical single
        # leading slash so those string guards and the clone-destination check hold.
        raise CompositionError(
            f"{profile_name}: {label} must be canonical with a single leading slash; got {value!r}"
        )
    if ".." in path.parts:
        raise CompositionError(f"{profile_name}: {label} must not contain '..'; got {value!r}")
    return path


def _resolve_fail_closed(path: Path) -> Path:
    """``Path.resolve()`` that still raises on a symlink loop: on 3.14 the non-strict resolve
    returns a looping path unresolved instead of raising RuntimeError (3.11/3.12), so the
    deepest existing ancestor is re-resolved strictly (ELOOP -> OSError)."""
    resolved = path.resolve()
    probe = resolved
    while not os.path.lexists(probe) and probe != probe.parent:
        probe = probe.parent
    try:
        probe.resolve(strict=True)
    except FileNotFoundError:
        pass  # a dangling link resolves non-strictly on every version; only ELOOP fails closed
    return resolved


def _mount_conflicts(host_path: Path, protected_root: Path) -> bool:
    """True when the resolved ``host_path`` equals ``protected_root``, lies under it,
    or is an ancestor of it — any of which exposes the protected subtree. The fleet
    Hermes root contains every ``<root>/profiles/<name>`` dir, so this bidirectional
    check covers "no path under $HERMES_HOME, the profile dir or their parents" in one
    test. Mirrors tools/path_security.py:15-34 (``resolve()`` follows symlinks and
    normalizes ``..``; ``relative_to`` detects containment), applied both directions
    and reimplemented locally to keep the offline renderer free of a core import. An
    unresolvable path fails closed."""
    try:
        resolved = _resolve_fail_closed(host_path)
        root = _resolve_fail_closed(protected_root)
    except (OSError, RuntimeError, ValueError):
        # RuntimeError: symlink loop (3.11/3.12); ValueError: embedded NUL. Fail closed.
        return True
    if resolved == root:
        return True
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        pass
    try:
        root.relative_to(resolved)
        return True
    except ValueError:
        pass
    return False


# terminal.docker_extra_args is appended VERBATIM to the container `run`
# (docker.py:1368-1401; the egress filter at :636-666 only touches env/network), a
# second channel beside docker_volumes. Allowlist only flags whose name AND value
# cannot select a host path, mount, socket, device, or namespace; every other flag, and
# every short flag, is refused, so the channel is closed by construction. Mounts keep
# exactly one policed channel, docker_volumes.
# Value True = the flag consumes a value (inline ``=value`` or the next token); False =
# boolean. Each permitted flag is a resource-limit, lifecycle, or hardening flag.
_EXTRA_ARG_ALLOWLIST: dict[str, bool] = {
    "--shm-size": True,
    "--cap-drop": True,
    "--memory": True,
    "--memory-swap": True,
    "--memory-reservation": True,
    "--cpus": True,
    "--cpu-shares": True,
    "--cpuset-cpus": True,
    "--pids-limit": True,
    "--ulimit": True,
    "--restart": True,
    "--stop-signal": True,
    "--stop-timeout": True,
    "--read-only": False,
    "--init": False,
    "--no-healthcheck": False,
}


def _reject_disallowed_extra_args(extra_args: list[str], profile_name: str) -> None:
    """Refuse any ``terminal.docker_extra_args`` flag not on ``_EXTRA_ARG_ALLOWLIST``.

    Tokens are walked left to right exactly as the container runtime parses them: a
    value-taking allowed flag consumes its value (an inline ``=value`` or the next
    token), and that value is never re-examined as a flag — so a mount flag can only
    take effect in a flag position, where the allowlist rejects it. A value-taking flag
    with an empty inline value, a missing value, or a space-separated value that is
    itself flag-like is refused (fail closed); the last case removes the only path by
    which a ``-v`` could be swallowed as a value instead of being rejected."""
    i = 0
    n = len(extra_args)
    while i < n:
        name, sep, inline = extra_args[i].strip().partition("=")
        arity = _EXTRA_ARG_ALLOWLIST.get(name)
        if arity is None:
            raise CompositionError(
                f"{profile_name}: terminal.docker_extra_args flag {name!r} is not on the "
                f"mount-safe allowlist (only vetted non-mount flags are permitted; mounts "
                f"must go through the policed docker_volumes set)"
            )
        if arity:
            if sep:
                value = inline
            else:
                value = extra_args[i + 1].strip() if i + 1 < n else ""
                if value and not value.startswith("-"):
                    i += 1
            if not value or (not sep and value.startswith("-")):
                raise CompositionError(
                    f"{profile_name}: terminal.docker_extra_args flag {name!r} must be "
                    f"followed by a value"
                )
        i += 1


# health: allow CC -- the closed mount set is decided in one place: workspace root, shared-learnings clone and install surfaces are each policed against the others
def _enforce_mount_composition(
    config: dict[str, Any],
    profile_name: str,
    workspace_root: Any,
    install_surfaces: Any,
    shared_learnings_root: Any,
    is_orchestrator: bool,
    descriptor: _SubstrateDescriptor,
) -> None:
    """Render one coworker profile's ``terminal.docker_volumes`` as an explicit,
    policed, closed set — the single final owner of the key (ISO-F13).

    The set is exactly: the profile's workspace root mounted read-write same-path,
    the MEM-F43 shared-learnings clone mount when a clone is configured (unchanged
    role split — rw orchestrator / ro worker), and each declared install surface
    mounted read-only same-path — and nothing else. Every host path must resolve
    OUTSIDE the fleet Hermes root ``get_default_hermes_root()`` (which contains every
    sibling ``<root>/profiles/<name>`` dir), and no completed entry may carry the
    ``:/workspace`` substring that ``docker.py:998`` reads as an explicit /workspace
    mount (which would suppress the auto cwd bind). Fails closed: an absent/null/blank
    ``workspace_root`` or a missing/non-bool ``container_persistent`` is a
    ``CompositionError``, never a silent default. Also forces
    ``docker_mount_cwd_to_workspace: true``."""
    protected_root = get_default_hermes_root()

    persistent = _get_dotted(config, "terminal.container_persistent")
    if not isinstance(persistent, bool):
        raise CompositionError(
            f"{profile_name}: terminal.container_persistent must be set explicitly to a "
            f"bool per role; got {persistent!r}"
        )

    # docker_volumes is not the only mount channel: terminal.docker_extra_args is
    # appended verbatim to `docker run` (docker.py:1368-1401), so a mount/host-exposure
    # flag there would bypass the closed set. Own that channel too — allowlist it.
    extra_args = _get_dotted(config, descriptor.key("extra_args"))
    if extra_args is not None:
        if not isinstance(extra_args, list):
            raise CompositionError(
                f"{profile_name}: terminal.docker_extra_args must be a list; "
                f"got {type(extra_args).__name__}"
            )
        for arg in extra_args:
            if not isinstance(arg, str):
                raise CompositionError(
                    f"{profile_name}: terminal.docker_extra_args entries must be strings; "
                    f"got {arg!r}"
                )
        _reject_disallowed_extra_args(extra_args, profile_name)

    ws_root = _require_abs_mount_path(workspace_root, "workspace_root", profile_name)
    ws = ws_root / profile_name / "workspace"

    if install_surfaces is None:
        install_surfaces = []
    if not isinstance(install_surfaces, list):
        raise CompositionError(
            f"{profile_name}: install_surfaces must be a list; "
            f"got {type(install_surfaces).__name__}"
        )
    surfaces = [
        _require_abs_mount_path(surface, "install_surface", profile_name)
        for surface in install_surfaces
    ]

    # A same-path mount whose host path begins with /workspace would put ":/workspace"
    # in its volume string (docker.py:998) and suppress the auto cwd->/workspace bind.
    for host in [ws, *surfaces]:
        if str(host).startswith("/workspace"):
            raise CompositionError(
                f"{profile_name}: mount host path {str(host)!r} must not begin with "
                f"'/workspace' (it would suppress docker_mount_cwd_to_workspace)"
            )

    # The shared-learnings clone (MEM-F43) is the ONLY entry an earlier writer may
    # legitimately have added. Recompute the permitted mount (recompute-and-compare,
    # never substring recognition) and refuse unless the current docker_volumes is
    # exactly that (clone configured) or empty (not) — this rejects any spec-injected
    # non-clone entry.
    clone_mount: Optional[str] = None
    if shared_learnings_root:
        _require_abs_mount_path(shared_learnings_root, "shared_learnings_root", profile_name)
        rw_mount = f"{shared_learnings_root}:{WIKI_MOUNT}"
        clone_mount = rw_mount if is_orchestrator else f"{rw_mount}:ro"

    current = _get_dotted(config, descriptor.key("volumes"))
    if current is not None and not isinstance(current, list):
        raise CompositionError(f"{profile_name}: terminal.docker_volumes must be a list")
    current_list = [str(v).strip() for v in current] if isinstance(current, list) else []
    expected_pre = [clone_mount] if clone_mount is not None else []
    if current_list != expected_pre:
        raise CompositionError(
            f"{profile_name}: terminal.docker_volumes carries an unexpected entry "
            f"{current_list!r}; only the shared-learnings mount may pre-exist mount composition"
        )

    checked = [("workspace_root", ws)]
    if shared_learnings_root:
        checked.append(("shared_learnings_root", Path(str(shared_learnings_root))))
    checked.extend(("install_surface", surface) for surface in surfaces)
    for label, host in checked:
        if _mount_conflicts(host, protected_root):
            raise CompositionError(
                f"{profile_name}: {label} {str(host)!r} resolves into or over the fleet "
                f"Hermes root {str(protected_root)!r}"
            )

    # No two -v may target the same container destination. Same-path mounts land at
    # their own host path; the clone lands at WIKI_MOUNT — an install surface equal to
    # WIKI_MOUNT would shadow the clone. Rejecting the collision keeps the set well-formed.
    destinations = [("workspace_root", str(ws))]
    if clone_mount is not None:
        destinations.append(("shared_learnings_root", WIKI_MOUNT))
    destinations.extend(("install_surface", str(surface)) for surface in surfaces)
    seen: dict[str, str] = {}
    for label, dest in destinations:
        if dest in seen:
            raise CompositionError(
                f"{profile_name}: {label} container destination {dest!r} collides with "
                f"an earlier mount ({seen[dest]})"
            )
        seen[dest] = label

    volumes = [f"{ws}:{ws}:rw"]
    if clone_mount is not None:
        volumes.append(clone_mount)
    volumes.extend(f"{surface}:{surface}:ro" for surface in surfaces)

    for entry in volumes:
        if ":/workspace" in entry:
            raise CompositionError(
                f"{profile_name}: composed volume {entry!r} contains ':/workspace'"
            )

    _set_dotted(config, descriptor.key("volumes"), volumes)
    _set_dotted(config, descriptor.key("mount_cwd_to_workspace"), True)


def _enforce_memory_policy(config: dict[str, Any]) -> None:
    """Raise per-agent memory caps to the fleet floor (never clamp a higher
    declared value down; each key independently) and force write_approval off.
    Mirrors ``_enforce_retention``: always writes the leaf so a stale or omitted
    value can never survive to disk. A non-integer declared cap floors to the
    minimum rather than propagating a malformed value."""
    for dotted, floor in _MEMORY_FLOOR.items():
        current = _get_dotted(config, dotted)
        try:
            current_int = int(current) if current is not None else 0
        except (TypeError, ValueError):
            current_int = 0
        _set_dotted(config, dotted, max(current_int, floor))
    for dotted, value in _MEMORY_INVARIANTS.items():
        _set_dotted(config, dotted, value)


def _enforce_curator(config: dict[str, Any]) -> None:
    """Force the curator safety invariants and floor backup.keep on ``config``,
    overriding a declared value and inserting an omitted one alike. Mirrors
    ``_enforce_memory_policy``: the two booleans are always overwritten so a stale
    or omitted value can never survive to disk, and keep is floor-MAX — a higher
    declared retention depth is preserved, a lower/0/absent/non-integer one is
    raised to the floor. Only the three safety leaves are touched, so per-role
    tuning merged from the resolved spec is left intact."""
    for dotted, value in _CURATOR_INVARIANTS.items():
        _set_dotted(config, dotted, value)
    declared = _get_dotted(config, "curator.backup.keep")
    try:
        declared_int = int(declared) if declared is not None else 0
    except (TypeError, ValueError, OverflowError):
        declared_int = 0
    _set_dotted(config, "curator.backup.keep", max(declared_int, _CURATOR_BACKUP_KEEP_FLOOR))


def _validate_approval_lists(config: dict[str, Any], *, include_allowlist: bool) -> None:
    """Fail closed on a malformed per-role approval list.

    A present top-level ``command_allowlist`` (coworker profiles only — DEFAULT's
    is force-emptied, so its submitted value is not trusted) and a present
    ``approvals.deny`` must each be a list of non-empty, non-whitespace strings: a
    blank member is a silently-inert deny rule or an over-broad allowlist entry,
    and a non-list is a spec error. Type-checked before any iteration so a hostile
    value raises ``CompositionError``, never a raw ``TypeError``.
    """
    to_check: list[tuple[str, Any]] = []
    if include_allowlist and "command_allowlist" in config:
        to_check.append(("command_allowlist", config["command_allowlist"]))
    approvals = config.get("approvals")
    # A present non-mapping approvals block is a spec error: the strip below
    # skips a non-dict value and it would be written raw, then the managed
    # overlay would silently replace it — so reject it here rather than fail open.
    if "approvals" in config and not isinstance(approvals, dict):
        raise CompositionError(
            f"approvals must be a mapping, got {type(approvals).__name__}"
        )
    if isinstance(approvals, dict) and "deny" in approvals:
        to_check.append(("approvals.deny", approvals["deny"]))
    for label, value in to_check:
        if not isinstance(value, list):
            raise CompositionError(f"{label} must be a list, got {type(value).__name__}")
        for member in value:
            if not isinstance(member, str) or not member.strip():
                raise CompositionError(
                    f"{label} entries must be non-empty strings, got {member!r}"
                )


def _strip_fleet_uniform_approvals(config: dict[str, Any]) -> None:
    """Remove the eight fleet-uniform keys (six ``approvals.*`` plus
    ``security.approval.transport`` / ``security.approval.transport_fallback``) from
    a per-profile config so the immutability split is disjoint — they live ONLY in
    the managed fragment (AC-3). The per-role ``approvals.deny`` floor is LEFT in
    place (it is read fresh-config per profile, so it is honored in-gateway too).
    Emptied ``approvals`` / ``security.approval`` / ``security`` mappings are pruned
    bottom-up so no empty dict is written and an unrelated ``security.*`` sibling is
    untouched."""
    for dotted in _GOV_APPROVALS_MANAGED:
        _pop_dotted(config, dotted)


def _force_default_allowlist_empty(config: dict[str, Any]) -> None:
    """Force the DEFAULT/multiplexer profile's top-level ``command_allowlist`` to
    ``[]`` — the in-gateway LAUNCH BASELINE, not steady-state isolation. The gateway
    process loads its permanent allowlist once at import from the launch (DEFAULT)
    profile (tools/approval.py:1304), so an empty list means unscoped in-gateway
    cron/webhook/api turns find nothing to bypass at the allowlist short-circuit
    (tools/approval.py:1181) and fall through to the deny resolvers. A routed
    profile's turn is governed by that profile's own allowlist
    (tools/approval.py:328-347, upstream 9c9e7ab6e5), not this one. Written
    explicitly and never by assumption: a declared non-empty allowlist is overwritten
    rather than trusted."""
    config["command_allowlist"] = []


def _strip_default_timezone(config: dict[str, Any]) -> None:
    """Drop any ``timezone`` from the DEFAULT/multiplexer profile config. The gateway
    promotes a non-empty ``timezone`` in the launch (DEFAULT) profile's config.yaml to
    the PROCESS-GLOBAL ``HERMES_TIMEZONE`` env var (gateway/run.py:2862-2865,
    presence-sensitive per :2654-2656); hermes_time._timezone_cache_identity then pins
    that single ("environment", tz) identity for EVERY multiplexed profile
    (hermes_time.py:48-51, :60-63), clobbering each coworker's own zone. The DEFAULT
    config inherits the base spine's timezone via ``_merged_spine_config``, so it is
    deleted here (empty == absent for both the bridge and hermes_time, both ``.strip()``)
    to leave the fleet zone unset and let each coworker profile resolve under its own
    ("config", path) identity. DEFAULT-only — coworker profiles keep their own timezone."""
    config.pop("timezone", None)


def _enforce_deny_floor(config: dict[str, Any]) -> None:
    """OVERWRITE ``approvals.deny`` with exactly the fixed force-push/tag/release
    deny floor on a rendered profile config.

    The floor is the never-bypassable backstop (it fires before the yolo / mode=off
    bypass), so it is a render-GUARANTEED fleet-safety property, not a per-role
    passthrough: the render SETS ``approvals.deny`` to ``_GOV_APPROVALS_DENY_FLOOR``
    on EVERY profile (builder, reviewer, DEFAULT), OVERWRITING whatever the coworker
    type or spine declared — so a spec that declares a weak or absent deny still
    ships the full floor. Despite the name, this is a centrally-enforced UNIFORM deny
    policy, NOT a union-minimum: a STRONGER per-profile deny an operator declared is
    intentionally replaced too (uniform fleet policy under central governance), which
    AC-GOV-F23-2 asserts. Runs AFTER the fleet-uniform strip so it operates on — and,
    when the strip pruned an emptied ``approvals`` block, re-creates — the per-profile
    approvals dict."""
    approvals = config.get("approvals")
    if not isinstance(approvals, dict):
        approvals = {}
        config["approvals"] = approvals
    approvals["deny"] = list(_GOV_APPROVALS_DENY_FLOOR)


def _refuse_raised_delegation_cap(config: dict[str, Any], profile: str) -> None:
    """Refuse a profile whose declared ``delegation.max_iterations`` is not null and not an
    integer of at least the managed cap. The managed fragment wins at load, so a lower cap
    would be raised. A non-integer cap (float, bool, string) is refused too: Hermes passes
    the value through as it is (10.0 runs 10 steps, true runs 1), so the managed 250 would
    change it silently. A null or absent cap is left as it is."""
    cap = _get_dotted(config, "delegation.max_iterations")
    pinned = _SAFETY_PINS_MANAGED["delegation.max_iterations"]
    if cap is None:
        return
    if type(cap) is not int:
        raise CompositionError(
            f"{profile}: delegation.max_iterations {cap!r} is not an integer; declare an integer "
            f"of at least the managed cap {pinned}, or no cap (the managed cap wins at load)")
    if cap < pinned:
        raise CompositionError(
            f"{profile}: delegation.max_iterations {cap} is below the managed cap {pinned}, "
            f"which wins at load and would raise it; drop the per-profile cap")


def refuse_raised_caps_on_target(hermes_root: Path, replaced: Iterable[str] = ()) -> None:
    """Run the cap refusal on the profiles already on the target. The managed fragment
    applies to every profile on the machine, not only to the ones a render writes: the
    root ``config.yaml`` (the default profile) and each ``profiles/<name>/config.yaml``
    are checked, except the profiles named in ``replaced`` (the install overwrites them
    with a render that already passed the refusal). A named profile is what core resolves
    as one (hermes_cli/profiles.py ``_iter_named_profile_dirs``): a valid profile id other
    than ``default`` (that name is always the root) whose dir is live (it has an identity
    marker and no tombstone); a symlinked profile dir counts. A config that cannot be read,
    does not parse or is not a mapping is refused: its cap cannot be checked."""
    from hermes_constants import PROFILE_ID_RE, named_profile_is_live

    skip = set(replaced)
    targets = [("default", hermes_root / "config.yaml")]
    profiles = hermes_root / "profiles"
    if profiles.is_dir():
        for entry in sorted(profiles.iterdir()):
            if (entry.name == "default" or entry.name in skip or not PROFILE_ID_RE.match(entry.name)
                    or not named_profile_is_live(entry)):
                continue
            targets.append((entry.name, entry / "config.yaml"))
    for name, path in targets:
        label = f"existing profile {name!r} ({path})"
        try:
            path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CompositionError(f"{label}: config cannot be read ({exc}); "
                                   "its delegation cap cannot be checked") from exc
        try:
            config = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise CompositionError(f"{label}: config cannot be read or parsed ({exc}); "
                                   "its delegation cap cannot be checked") from exc
        if config is None:
            continue
        if not isinstance(config, dict):
            raise CompositionError(f"{label}: config is not a mapping; its delegation cap cannot be checked")
        _refuse_raised_delegation_cap(config, label)


# The fleet installer writes this file into the Hermes root after the managed fragment is in force
# (openshell/installer.py ``_write_floor_marker``). It lives outside the fragment, so a fragment that
# is later deleted or truncated still reads as an installed fleet that lost its floor.
# nv-fleet-gates and the installer keep their own copy of the name (the plugins load apart).
MANAGED_FLOOR_MARKER = ".nv-fleet-managed-floor"


def floor_marker_present(hermes_root: Optional[Path] = None) -> bool:
    """True when the Hermes root carries the fleet installer's managed-floor marker."""
    if hermes_root is None:
        from hermes_constants import get_default_hermes_root
        hermes_root = get_default_hermes_root()
    marker = Path(hermes_root) / MANAGED_FLOOR_MARKER
    return marker.is_file() or marker.is_symlink()


def refuse_lower_managed_cap(managed: Any, label: str) -> None:
    """The cap refusal on an existing managed mapping: the merge would replace a lower (or
    non-integer) managed cap with the pin, raising every profile's cap."""
    if isinstance(managed, dict):
        _refuse_raised_delegation_cap(managed, label)


def managed_policy_refusal(*, require_pins: bool = False, hermes_root: Optional[Path] = None) -> Optional[str]:
    """Why this process cannot rely on the managed fragment, or None.

    Core reads the managed ``config.yaml`` fail-open: an unreadable or malformed file, or a
    config backend that does not apply the managed scope, leaves every profile without the
    fleet floor (the safety pins, the approval keys, the fleet role map). This check is
    fail-closed, as the user that runs it. A fleet is expected when ``require_pins`` is set or
    the Hermes root carries the installer's marker (``MANAGED_FLOOR_MARKER``):

    - no managed dir, or no ``config.yaml`` in it: a refusal when a fleet is expected, else None;
    - the file exists but the active config backend does not apply the managed scope;
    - the file cannot be read, does not parse, or is not a mapping;
    - a fleet is expected, or the fragment names one (the nv-fleet-gates ``profile_roles`` map),
      and the parsed fragment does not carry both safety pins with their exact type and value.
    """
    from hermes_cli import managed_scope
    from hermes_cli.config_backend import get_config_backend

    try:
        expected = require_pins or floor_marker_present(hermes_root)
        managed_dir = managed_scope.get_managed_dir()
        if managed_dir is None:
            return "no managed dir resolves, but the fleet's managed fragment is expected" if expected else None
        path = managed_dir / "config.yaml"
        try:
            path.stat()  # config-reader: ok — the managed scope file (not a profile's user layer), as managed_scope stats it
        except FileNotFoundError:
            return f"no managed fragment at {path}, but the fleet's managed fragment is expected" if expected else None
        backend = get_config_backend()
        if not backend.honors_managed_config():
            return (f"the config backend {getattr(backend, 'name', type(backend).__name__)!r} does not "
                    f"apply the managed fragment {path}")
        loaded = managed_scope.load_managed_config(strict=True)
        # Core reads a non-mapping document as an empty fragment; the raw parse tells the two apart.
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))  # config-reader: ok — the managed scope file, re-read only to see a non-mapping document core drops
    except Exception as exc:  # fail closed: any failure to read the fragment is a refusal, with the traceback logged
        _logger.warning("managed fragment check failed", exc_info=True)
        return f"the managed fragment cannot be read or parsed by this user ({type(exc).__name__}: {exc})"
    if raw is not None and not isinstance(raw, dict):
        return f"the managed fragment {path} is not a mapping"
    if not isinstance(loaded, dict):
        return f"the managed fragment {path} is not a mapping"
    if expected or _get_dotted(raw or {}, f"{_FLEET_GATES_SETTINGS}.profile_roles") is not None:
        for dotted, value in _SAFETY_PINS_MANAGED.items():
            got = _get_dotted(loaded, dotted)
            if type(got) is not type(value) or got != value:
                return (f"the managed fragment {path} does not pin {dotted}: {value!r} (it reads {got!r}); "
                        "re-run the fleet install to write it")
    return None


def _build_managed_fragment(profile_roles: dict[str, str],
                            expected_ssh_host: Optional[dict[str, str]] = None,
                            *, disable_install_scan: bool = False) -> dict[str, Any]:
    """Build the machine-wide managed-scope fragment: the eight fleet-uniform
    approval keys (GOV-F23), the safety pins (_SAFETY_PINS_MANAGED) and the
    FLEET-F62 fleet role map. The operator installs
    this one file to ``$HERMES_MANAGED_DIR/config.yaml`` (else
    ``/etc/hermes/config.yaml``); native ``_load_config_impl`` deep-merges it
    (managed-wins) onto every profile.

    ``profile_roles`` ({profile: "orchestrator"|"worker"}) is emitted into the
    nv-fleet-gates settings at the MANAGED scope, not per-profile config, because the
    veto's fleet-admin gate reads the role from there — a worker must not be able to
    rewrite its own role by editing its own config (nv-fleet-gates prefers the managed
    map over the per-profile fallback).

    ``expected_ssh_host`` ({profile: sandbox host}), for the remote-ssh substrate
    (OSH-F63), is pinned at the same managed scope so the veto's host-binding predicate
    anchors each profile to its OWN sandbox host from a map a worker cannot forge via
    its per-profile config.

    ``disable_install_scan`` emits ``plugins.scan_on_install: false`` (OSH-F64 §D6).
    Passed True only for an openshell fleet with ``egress.pinned_offline_lane: true``:
    there the sha-pinned first-party fleet plugins are installed OFFLINE from the
    operator mirror with GitHub egress closed, and the install-time scanner's DANGEROUS
    verdict (which ``--force`` cannot override) would otherwise refuse them. Every other
    fleet (plain-host/container, and an openshell fleet outside that lane) leaves the flag
    unset so scanning stays ON."""
    fragment: dict[str, Any] = {}
    for dotted, value in (*_GOV_APPROVALS_MANAGED.items(), *_SAFETY_PINS_MANAGED.items()):
        _set_dotted(fragment, dotted, value)
    _set_dotted(fragment, f"{_FLEET_GATES_SETTINGS}.profile_roles", dict(profile_roles))
    if expected_ssh_host:
        _set_dotted(fragment, f"{_FLEET_GATES_SETTINGS}.expected_ssh_host", dict(expected_ssh_host))
    if disable_install_scan:
        _set_dotted(fragment, "plugins.scan_on_install", False)
    return fragment
def _engage_alias_nodes(config: dict[str, Any], platform: str) -> list[dict[str, Any]]:
    """Every loader-alias location a controlled key can occupy for ``platform``:
    root ``<p>``, ``platforms.<p>``, ``gateway.<p>``, ``gateway.platforms.<p>``.
    The loader bridges values from these locations over ``platforms.<p>.extra`` at
    load time (gateway/config.py:1676-1809 lifts require_mention/mention_patterns/
    free_response_channels), so a stale inherited value left in any of them would
    override the rendered gate — which is why they are all stripped."""
    nodes: list[dict[str, Any]] = []

    def _add(node: Any) -> None:
        if isinstance(node, dict) and not any(node is seen for seen in nodes):
            nodes.append(node)

    _add(config.get(platform))
    platforms = config.get("platforms")
    if isinstance(platforms, dict):
        _add(platforms.get(platform))
    gateway = config.get("gateway")
    if isinstance(gateway, dict):
        _add(gateway.get(platform))
        gplatforms = gateway.get("platforms")
        if isinstance(gplatforms, dict):
            _add(gplatforms.get(platform))
    return nodes


def _strip_engage_key(config: dict[str, Any], platform: str, key: str) -> set[int]:
    """Pop ``key`` from every alias location and its nested ``extra`` block. Return
    the ``id()``s of alias nodes a value was actually removed from, so only a block
    the strip itself emptied is later pruned — a pre-existing empty noncanonical
    block must survive for RT-F01's canonical-layout check to reject it."""
    removed: set[int] = set()
    for node in _engage_alias_nodes(config, platform):
        hit = False
        if key in node:
            del node[key]
            hit = True
        extra = node.get("extra")
        if isinstance(extra, dict) and key in extra:
            del extra[key]
            hit = True
        if hit:
            removed.add(id(node))
    return removed


def _engage_extra_target(config: dict[str, Any], platform: str) -> dict[str, Any]:
    """The canonical write destination ``config["platforms"][<p>]["extra"]``,
    created as needed. Never replaces an existing block, so unrelated keys (token,
    enabled, a hand-set extra value, an inherited scope) are preserved."""
    platforms = config.setdefault("platforms", {})
    if not isinstance(platforms, dict):
        raise CompositionError(
            f"config 'platforms' must be a mapping to render engage keys, "
            f"got {type(platforms).__name__}")
    block = platforms.setdefault(platform, {})
    if not isinstance(block, dict):
        raise CompositionError(
            f"config 'platforms.{platform}' must be a mapping, got {type(block).__name__}")
    extra = block.setdefault("extra", {})
    if not isinstance(extra, dict):
        raise CompositionError(
            f"config 'platforms.{platform}.extra' must be a mapping, got {type(extra).__name__}")
    return extra


def _is_blank_or_wildcard(value: Any) -> bool:
    """A member meaning "no restriction" to an adapter: a blank/whitespace id or the
    ``*`` wildcard. An empty allowlist is treated as unrestricted by the resolvers,
    so such a member silently widens access — blanket-forward."""
    return str(value).strip() in ("", "*")


def _bounded_ids(values: Any, what: str) -> list[Any]:
    """Validate a bounded, non-wildcard allowlist (always-on channels or
    sender_scope). Missing/empty, a scalar, or any blank/``*`` member all mean "no
    restriction" and are refused rather than rendered. Each member must be a string or
    a non-boolean integer id (Telegram chat ids are numeric); None, a mapping, a float
    or a bool is refused (bool is an int subclass, so it is excluded explicitly)."""
    if isinstance(values, str) or not isinstance(values, list) or not values:
        raise CompositionError(
            f"{what} must be a non-empty list of ids; empty, missing or a bare "
            "scalar would blanket-forward (an empty allowlist is unrestricted)")
    for v in values:
        if not (isinstance(v, str) or (isinstance(v, int) and not isinstance(v, bool))):
            raise CompositionError(
                f"{what} member {v!r} must be a string or non-boolean integer id")
    if any(_is_blank_or_wildcard(v) for v in values):
        raise CompositionError(
            f"{what} contains a blank or '*' wildcard member (blanket-forward); "
            "list exact ids")
    return list(values)


def _bounded_patterns(values: Any, platform: str) -> list[str]:
    """Validate the non-empty pattern list a ``pattern`` mode requires. A blank
    pattern matches everything, and a syntactically-invalid one is silently dropped
    by the adapter (degrading ``pattern`` → mention-only), so every element must be
    a non-empty string that compiles as a regex."""
    if isinstance(values, str) or not isinstance(values, list) or not values:
        raise CompositionError(
            f"engage mode 'pattern' for platform {platform!r} requires a non-empty "
            "'patterns' list")
    if any(not isinstance(p, str) or not p.strip() for p in values):
        raise CompositionError(
            f"engage mode 'pattern' for platform {platform!r} requires non-empty "
            "string patterns (a blank pattern matches everything)")
    for p in values:
        try:
            re.compile(p)
        except re.error as exc:
            raise CompositionError(
                f"engage mode 'pattern' for platform {platform!r}: invalid regex {p!r} "
                f"({exc}) — the adapter would drop it, degrading pattern to mention-only"
            ) from exc
    return list(values)


def _render_engage(config: dict[str, Any]) -> None:
    """Translate the plugin's ``config.engage`` block into the concrete per-platform
    gate keys the adapters read under ``platforms.<p>.extra``, then remove the inert
    ``engage`` pseudo-key. Deterministic (canonical reset + alias strip), fail-closed
    for unsupported platform/mode combinations, and never emits an unrestricting
    (blanket-forward) gate. Registers no routing hook — engagement stays per-profile
    adapter config. See website/docs/user-guide/fleet-engage-modes.md."""
    engage = config.pop("engage", None)
    if engage is None:
        return
    if not isinstance(engage, dict):
        raise CompositionError(
            f"engage must be a mapping of platform -> spec, got {type(engage).__name__}")
    _detach_shared_engage_blocks(config, [str(p) for p in engage])
    for platform, block in engage.items():
        _render_engage_platform(config, str(platform), block)


def _detach_shared_engage_blocks(config: dict[str, Any], platform_names: list[str]) -> None:
    """Give every engage platform block its own dict identity at each loader-alias
    location, so an in-place render of one platform cannot pollute another that
    shares the same object via a YAML anchor (``platforms: {slack: &a {...},
    telegram: *a}`` survives ``_deep_merge``'s subtree-insert path). A deep copy of
    an already-unique block is value-equal, so a spec without cross-referenced blocks
    renders identically; copying each block also detaches a shared nested ``extra``."""
    parents: list[dict[str, Any]] = [config]
    platforms = config.get("platforms")
    if isinstance(platforms, dict):
        parents.append(platforms)
    gateway = config.get("gateway")
    if isinstance(gateway, dict):
        parents.append(gateway)
        gplatforms = gateway.get("platforms")
        if isinstance(gplatforms, dict):
            parents.append(gplatforms)
    for parent in parents:
        for platform in platform_names:
            block = parent.get(platform)
            if isinstance(block, dict):
                parent[platform] = copy.deepcopy(block)


def _render_engage_platform(config: dict[str, Any], platform: str, block: Any) -> None:
    caps = _ENGAGE_CAPS.get(platform)
    if caps is None:
        raise CompositionError(
            f"engage-mode rendering not supported for platform {platform!r}; "
            "supported: slack, discord, telegram")
    if not isinstance(block, dict):
        raise CompositionError(
            f"engage spec for platform {platform!r} must be a mapping, "
            f"got {type(block).__name__}")

    # Reject any key outside the engage vocabulary BEFORE reading mode/rendering, so a
    # misspelled control key (e.g. sender_scpoe) fails closed instead of being silently
    # dropped — dropping an intended sender_scope would render an unrestricted profile.
    unknown = set(block) - {"mode", "patterns", "channels", "sender_scope"}
    if unknown:
        raise CompositionError(
            f"config.engage.{platform} has unknown key(s): "
            f"{', '.join(sorted(repr(k) for k in unknown))}; "
            "supported: mode, patterns, channels, sender_scope")

    mode = block.get("mode")
    modes = caps["modes"]
    # isinstance guard first: a non-string mode (e.g. a YAML list) is unhashable
    # and ``in`` would raise TypeError instead of failing closed.
    if not isinstance(mode, str) or mode not in _ALL_ENGAGE_MODES:
        raise CompositionError(
            f"unknown engage mode {mode!r} for platform {platform!r}; "
            f"supported modes: {', '.join(_ALL_ENGAGE_MODES)}")
    if mode not in modes:
        raise CompositionError(
            f"engage mode {mode!r} not supported for platform {platform!r}; "
            f"supported for {platform}: {', '.join(modes)}")

    canonical = copy.deepcopy(modes[mode])
    if mode == "pattern":
        canonical["mention_patterns"] = _bounded_patterns(block.get("patterns"), platform)
    elif mode == "always-on":
        canonical[caps["free_response_key"]] = _bounded_ids(
            block.get("channels"),
            f"engage always-on channels for platform {platform!r}")

    # Strip every controlled key (the union of the platform's mode-dict keys) from
    # ALL aliases, then write the canonical set to platforms.<p>.extra so nothing
    # bridges over it at load time. update() preserves unrelated keys in that extra.
    controlled = {key for md in modes.values() for key in md}
    stripped: set[int] = set()
    for key in controlled:
        stripped |= _strip_engage_key(config, platform, key)
    target = _engage_extra_target(config, platform)
    target.update(canonical)

    # Scope + scope-bypass keys are handled apart from the mode keys, and ONLY when the
    # coworker declares sender_scope: the scope key (allowed_channels/allowed_chats) and
    # each per-platform bypass key (a key that overrides the scope allowlist — Telegram
    # guest_mode, Slack reaction_trigger_target) are stripped from every alias and written
    # to their neutral value, making the declared scope authoritative. When sender_scope
    # is OMITTED both are left ENTIRELY UNTOUCHED (ADR §Design §3.2): a canonical bypass
    # value stays active (the operator's explicit choice, with no declared scope to widen),
    # and a bypass left only at a noncanonical alias is NOT relocated — RT-F01's
    # _require_canonical_platform_layout rejects the surviving noncanonical block
    # (fail-closed), so it is never silently relocated to canonical and activated.
    if "sender_scope" in block:
        scope = _bounded_ids(
            block.get("sender_scope"),
            f"engage sender_scope for platform {platform!r}")
        scope_key = caps["scope_key"]
        stripped |= _strip_engage_key(config, platform, scope_key)
        target[scope_key] = scope
        for bkey, breset in caps.get("scope_bypass", {}).items():
            stripped |= _strip_engage_key(config, platform, bkey)
            target[bkey] = copy.deepcopy(breset)

    _prune_vacuous_noncanonical(config, platform, stripped)


def _is_vacuous_platform_block(block: Any) -> bool:
    """A platform block the engage strip emptied: no keys, or only an empty
    ``extra`` mapping."""
    if not isinstance(block, dict):
        return False
    if not block:
        return True
    return set(block) == {"extra"} and isinstance(block.get("extra"), dict) and not block["extra"]


def _prune_vacuous_noncanonical(config: dict[str, Any], platform: str, stripped_ids: set[int]) -> None:
    """Remove a NONCANONICAL platform alias (root ``<p>``, ``gateway.<p>``,
    ``gateway.platforms.<p>``) ONLY when the controlled-key strip is what emptied it
    (its ``id()`` is in ``stripped_ids``), so it does not trip RT-F01's
    ``_require_canonical_platform_layout``. A pre-existing empty block, a block still
    carrying unrelated config, and the canonical ``platforms.<p>`` are all left for
    RT-F01 to reject — pruning any of them would weaken that check."""
    def _prune(parent: Any) -> None:
        if not isinstance(parent, dict):
            return
        block = parent.get(platform)
        if (isinstance(block, dict) and id(block) in stripped_ids
                and _is_vacuous_platform_block(block)):
            parent.pop(platform, None)

    _prune(config)
    gateway = config.get("gateway")
    if isinstance(gateway, dict):
        _prune(gateway)
        gplatforms = gateway.get("platforms")
        if isinstance(gplatforms, dict):
            _prune(gplatforms)


def _require_canonical_profile_names(
    types: dict[str, Any], default_profile: str, orchestrator_profile: str
) -> None:
    """Refuse a spec whose profile names would desynchronize the multiplex joins.

    A coworker type name is used byte-identically as its profile directory, its
    ``park_non_fleet_profiles`` roster entry, and any webhook ``profile:`` binding,
    so all three must agree with what ``profiles_to_serve`` will serve: the root
    is always served as the literal ``"default"`` and named profiles are stored
    canonical (lowercase, validated). A ``default_profile`` other than
    ``"default"``, a coworker type named ``default`` (whose dir would collide
    with the multiplexer root), an ``orchestrator_profile`` absent from the
    roster, or a non-canonical / reserved type name each breaks a join.
    """
    if default_profile != "default":
        raise CompositionError(
            f"default_profile must be 'default' (the multiplexer root), got {default_profile!r}"
        )
    if "default" in types:
        raise CompositionError(
            "a coworker type may not be named 'default' — it collides with the multiplexer root"
        )
    if _MANAGED_FRAGMENT_DIR in types:
        raise CompositionError(
            f"a coworker type may not be named {_MANAGED_FRAGMENT_DIR!r} — it collides "
            f"with the machine-wide managed-scope fragment directory (out_root/{_MANAGED_FRAGMENT_DIR})"
        )
    if orchestrator_profile not in types:
        raise CompositionError(
            f"orchestrator_profile {orchestrator_profile!r} is not one of the declared coworker types"
        )
    for tname in types:
        if not isinstance(tname, str):
            raise CompositionError(f"coworker type name is not a string: {tname!r}")
        try:
            canonical = normalize_profile_name(tname)
            validate_profile_name(tname)
        except ValueError as exc:
            raise CompositionError(
                f"coworker type {tname!r} is not a valid profile name: {exc}"
            ) from exc
        if canonical != tname:
            raise CompositionError(
                f"coworker type {tname!r} is not canonical (expected {canonical!r})"
            )


def _enforce_multiplex(default_config: dict[str, Any]) -> None:
    """Force the DEFAULT profile into multiplexer mode.

    Written explicitly and never by assumption: a spec that omits the key — or
    sets a hostile root ``multiplex_profiles: false`` — must still render a
    multiplexing default. Core reads the ROOT spelling with precedence over the
    nested ``gateway.*`` one, so a surviving root value would win; POP both
    spellings, then write only the canonical nested key. A spec's
    ``multiplex_profile_allowlist`` is popped too: core no longer reads it (config
    migration 42 -> 43 deletes it), so the multiplexer serves every live, unparked
    named profile and the fleet is scoped by ``park_non_fleet_profiles`` instead.
    (The ``GATEWAY_MULTIPLEX_PROFILES`` env override is the operator's deployment
    box, outside a render's reach.)
    """
    nested = default_config.get("gateway")
    for key in ("multiplex_profiles", "multiplex_profile_allowlist"):
        default_config.pop(key, None)
        if isinstance(nested, dict):
            nested.pop(key, None)
    _set_dotted(default_config, "gateway.multiplex_profiles", True)


def park_non_fleet_profiles(roster: list[str]) -> list[str]:
    """Park every live named profile outside ``roster`` so the multiplexing DEFAULT
    serves exactly ``default`` + the roster.

    Writes the same ``gateway.parked`` marker that ``hermes -p <name> gateway stop``
    writes, which ``profiles_to_serve`` skips; a roster profile is never touched,
    and an already-parked profile is left alone, so a re-run is a no-op. A
    ``gateway.standalone`` profile is skipped: it already opted out of the host,
    which never parks one (hermes_cli/gateway_profile_lifecycle.py). Returns the
    names parked by this call.
    """
    from hermes_cli.profiles import parked_marker_path, profiles_to_serve

    fleet = set(roster)
    parked: list[str] = []
    for name, home in profiles_to_serve(True, include_parked=True):
        if name == "default" or name in fleet:
            continue
        marker = parked_marker_path(home)
        if not marker.exists():
            marker.touch()
            parked.append(name)
    return parked


# Supervision floor (FLEET-F62). The DEFAULT multiplexer gateway runs as a
# systemd Type=notify service, which emits WatchdogSec (and Type=notify, not
# Type=simple) ONLY when gateway.systemd_watchdog_seconds > 0
# (hermes_cli/gateway.py). An absent/0/below-floor value would ship no watchdog (or
# one too tight), so the render FLOORS it to >= 30s on the DEFAULT profile: a value the
# core coercer drops (bool, out-of-range, malformed string, absent/0) or a coerced value
# below the floor is forced to the floor; a coerced value >= 30 — an int or a valid
# decimal string like "90" — is kept. Root and nested spellings are both popped first (core reads
# the root spelling with precedence over gateway.*), then only the canonical nested
# key is written — the same pop-both shape as _enforce_multiplex, so a hostile root
# value cannot defeat the floor.
_SYSTEMD_WATCHDOG_FLOOR = 30


def _enforce_watchdog_floor(default_config: dict[str, Any]) -> None:
    from gateway.config import coerce_systemd_watchdog_seconds

    # Take the value the loader would resolve: the ROOT spelling wins over the nested
    # gateway.* one (gateway/config.py from_dict), then run it through the SAME core
    # coercion the runtime uses so a bool, an out-of-range int (which the runtime would
    # coerce to 0 = supervision disabled) or a malformed string cannot slip below the
    # floor. Anything the coercion drops, or a valid value under 30, is raised to 30; a
    # valid value >= 30 is kept. Both spellings are popped so a surviving root value
    # cannot override the nested one written back.
    if "systemd_watchdog_seconds" in default_config:
        effective = default_config["systemd_watchdog_seconds"]
    else:
        effective = _get_dotted(default_config, "gateway.systemd_watchdog_seconds")
    coerced = coerce_systemd_watchdog_seconds(effective)
    value = max(coerced, _SYSTEMD_WATCHDOG_FLOOR)
    default_config.pop("systemd_watchdog_seconds", None)
    nested = default_config.get("gateway")
    if isinstance(nested, dict):
        nested.pop("systemd_watchdog_seconds", None)
    _set_dotted(default_config, "gateway.systemd_watchdog_seconds", value)


def _resolve_session_mode(
    default_config: dict[str, Any], resolved_by_type: dict[str, dict[str, Any]]
) -> dict[str, bool]:
    """Resolve the single fleet-wide session mode from every EXPLICIT declaration.

    Phase A of the two-phase session-mode render: a session mode is a
    gateway-wide property (one shared SessionStore under multiplex), so it is
    resolved ONCE before any profile is rendered — a per-coworker loop could not
    detect coworker-vs-coworker divergence or propagate a late declaration.

    Collects ``session_mode`` from ``default_config`` (the gateway-level field)
    and from each resolved coworker ``config``. An OMITTED declaration
    contributes no opinion, so a lone coworker declaration sets the gateway-wide
    mode and an omit-vs-explicit pair is not a conflict. Two genuinely divergent
    EXPLICIT declarations (any pair), an unknown value, or ``agent-shared`` (the
    native Bot Chat lane, not a flag mode) each fail closed pre-startup. Returns
    the store-lane flags for the resolved mode.
    """
    declarations: list[tuple[str, Any]] = []
    if "session_mode" in default_config:
        declarations.append(("default_config.session_mode", default_config["session_mode"]))
    for tname, resolved in resolved_by_type.items():
        cfg = resolved.get("config") or {}
        if "session_mode" in cfg:
            declarations.append((f"coworker {tname!r} config.session_mode", cfg["session_mode"]))

    modes: set[str] = set()
    for where, mode in declarations:
        # isinstance BEFORE membership: an unhashable value (e.g. a YAML list)
        # would raise a raw TypeError from ``in``, failing OPEN.
        if not isinstance(mode, str) or mode not in _SESSION_MODE_FLAGS:
            if mode == _AGENT_SHARED_MODE:
                raise CompositionError(
                    f"{where}: 'agent-shared' is not a session-isolation mode — it is the "
                    f"always-on native Bot Chat lane (one conversation per coworker, resolved "
                    f"by exact title). Remove session_mode; the Bot Chat lane is always on."
                )
            raise CompositionError(
                f"{where}: unknown session_mode {mode!r} — expected one of "
                f"{sorted(_SESSION_MODE_FLAGS)}"
            )
        modes.add(mode)

    if len(modes) > 1:
        raise CompositionError(
            f"conflicting session_mode declarations {sorted(modes)}: the multiplex gateway "
            f"keys every profile through ONE gateway-wide SessionStore, so the fleet has a "
            f"single session mode. Declare one mode ("
            f"{', '.join(f'{w}={m!r}' for w, m in declarations)}). Per-(profile, platform) "
            f"session modes are the open upstream ask UA-5, not configurable here."
        )
    mode = modes.pop() if modes else _DEFAULT_SESSION_MODE
    return dict(_SESSION_MODE_FLAGS[mode])


def _strip_session_flags(block: Any) -> None:
    """Remove the two controlled flags from a platform block (bare on the block
    or under its ``extra``), pruning an ``extra`` the strip emptied. Any
    unrelated content is left in place so ``_require_canonical_platform_layout``
    still rejects a genuinely malformed block."""
    if not isinstance(block, dict):
        return
    extra = block.get("extra")
    if isinstance(extra, dict):
        for key in _SESSION_FLAG_KEYS:
            extra.pop(key, None)
        if not extra:
            block.pop("extra", None)
    for key in _SESSION_FLAG_KEYS:
        block.pop(key, None)


def _prune_empty(container: dict[str, Any], key: str) -> None:
    """Remove ``key`` from ``container`` iff it now maps to an empty dict."""
    value = container.get(key)
    if isinstance(value, dict) and not value:
        container.pop(key, None)


def _mirror_and_strip_platform_flags(config: dict[str, Any], flags: dict[str, bool]) -> None:
    """Mirror the resolved flags into every canonical ``platforms.<p>.extra`` and
    strip them from every alias location the loader would merge, so the store
    lane and the EFFECTIVE merged adapter lane cannot diverge.

    The loader merges ``gateway.platforms.<p>`` then ``platforms.<p>`` then
    ``gateway.<p>`` into one ``PlatformConfig.extra`` with ``gateway.<p>`` winning
    last (gateway/config.py:1599-1637), so a divergent value at any alias would
    otherwise override the canonical one; stripping all aliases leaves the
    canonical ``platforms.<p>.extra`` as the sole surviving source.
    """
    canon = dict(flags)

    platforms = config.get("platforms")
    if isinstance(platforms, dict):
        for block in platforms.values():
            if not isinstance(block, dict):
                continue
            # Clear any stale flag spelling on the canonical block first (bare on
            # the block or under .extra) so the mirror below is the sole surviving
            # source of both flags.
            _strip_session_flags(block)
            if "extra" in block:
                # A present but non-mapping 'extra' (including None) is malformed;
                # leave it untouched so _require_canonical_platform_layout rejects it.
                if not isinstance(block["extra"], dict):
                    continue
                extra = block["extra"]
            else:
                extra = {}
                block["extra"] = extra
            extra.update(canon)

    gateway = config.get("gateway")
    if isinstance(gateway, dict):
        gw_platforms = gateway.get("platforms")
        if isinstance(gw_platforms, dict):
            for pname in list(gw_platforms):
                _strip_session_flags(gw_platforms[pname])
                _prune_empty(gw_platforms, pname)
            _prune_empty(gateway, "platforms")
        for key in list(gateway):
            if key != "platforms" and _is_platform_key(key):
                _strip_session_flags(gateway[key])
                _prune_empty(gateway, key)

    for key in list(config):
        if key != "platforms" and _is_platform_key(key):
            _strip_session_flags(config[key])
            _prune_empty(config, key)

    _prune_empty(config, "gateway")


def _apply_session_mode(config: dict[str, Any], flags: dict[str, bool], is_default: bool) -> None:
    """Serialize the resolved fleet session mode onto one rendered profile.

    Phase B, called per profile after ``_enforce_retention`` and before
    ``_require_canonical_platform_layout``. DEFAULT is the serialization owner: it
    carries the store-lane flags at the top level, the exact config the multiplex
    SessionStore reads (gateway/config.py:1220-1221 -> gateway/session.py:2010-2017).
    A non-default profile carries NO gateway-global copy (the store never reads a
    secondary profile's config), so any it declared is stripped. Every profile
    that wires a platform gets the flags mirrored into its canonical
    ``platforms.<p>.extra`` and every alias spelling stripped. The
    ``session_mode`` pseudo-key (a plugin-own input with no core reader) is
    removed from every profile.
    """
    config.pop("session_mode", None)
    nested_default = config.get("default_config")
    if isinstance(nested_default, dict):
        nested_default.pop("session_mode", None)

    # Strip any raw/aliased store-flag spelling everywhere first — the store
    # reads only the DEFAULT profile's TOP-LEVEL flags, so a top-level or
    # gateway.* copy is either inert-but-hostile (a coworker) or not the store
    # lane (gateway.* on DEFAULT). DEFAULT then re-writes the canonical top-level.
    gateway = config.get("gateway")
    for key in _SESSION_FLAG_KEYS:
        config.pop(key, None)
        if isinstance(gateway, dict):
            gateway.pop(key, None)
    if is_default:
        for key, value in flags.items():
            _set_dotted(config, key, value)

    _mirror_and_strip_platform_flags(config, flags)


def _iter_noncanonical_platform_keys(config: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield ``(location, platform)`` for every platform-named key spelled outside
    the canonical ``platforms.<x>`` map: a top-level key, a ``gateway.<x>`` key,
    or a ``gateway.platforms.<x>`` key.

    Platform membership is tested with the ``Platform(key)`` constructor (which
    also resolves dynamically-registered plugin platforms), never by iterating the
    enum. Layout detection is kept independent of ``platform_binds_port``:
    recognizing WHERE a platform is declared is a separate concern from deciding
    WHETHER it binds a port, and the two checks must not share a predicate.
    """
    for key in config:
        if _is_platform_key(key):
            yield "top-level", key
    gateway = config.get("gateway")
    if isinstance(gateway, dict):
        for key in gateway:
            if _is_platform_key(key):
                yield "gateway", key
        gw_platforms = gateway.get("platforms")
        if isinstance(gw_platforms, dict):
            for key in gw_platforms:
                if _is_platform_key(key):
                    yield "gateway.platforms", key


def _require_canonical_platform_layout(config: dict[str, Any]) -> None:
    """Refuse a platform block spelled non-canonically or carrying a non-mapping
    ``extra``.

    A platform can hide from the port-binding / route checks two ways: an alias
    location (top-level ``<platform>``, ``gateway.<platform>``,
    ``gateway.platforms.<platform>``), and a non-canonical spelling of the key
    under ``platforms`` — core normalizes ``"Webhook"`` and ``" webhook "`` to
    ``Platform.WEBHOOK`` and enables the listener, but the checks below match the
    canonical value string. Both are refused, so exactly one canonical place
    remains where a port binder or a route can live. A present ``extra`` that is
    not a mapping is refused too: left in place it would be written to
    ``config.yaml`` and break the runtime platform merge, discarding the
    multiplex/allowlist enforcement the loader would otherwise apply.
    """
    from gateway.config import Platform

    platforms = config.get("platforms")
    if isinstance(platforms, dict):
        for key, block in platforms.items():
            if isinstance(key, str):
                try:
                    canonical = Platform(key).value
                except ValueError:
                    canonical = None
                if canonical is not None and key != canonical:
                    raise CompositionError(
                        f"platform {key!r} under 'platforms' must use its canonical name {canonical!r}"
                    )
            if isinstance(block, dict) and "extra" in block and not isinstance(block["extra"], dict):
                raise CompositionError(f"platforms.{key}: 'extra' must be a mapping")
    for location, platform in _iter_noncanonical_platform_keys(config):
        raise CompositionError(
            f"platform {platform!r} must be declared under 'platforms.{platform}', "
            f"not as {location}.{platform}"
        )


def _validate_webhook_routes(default_config: dict[str, Any], served: set[str],
                             ingress_route: Optional[str] = None) -> None:
    """Every webhook route on the DEFAULT profile carries its OWN non-empty secret
    and an EXPLICIT ``profile:`` binding to a served profile.

    Stricter than native (which permits global-secret inheritance and treats an
    omitted ``profile`` as ``default``) so a fleet route can never fall back to a
    shared secret or an implicit binding. Under ``ingress:`` (ING-F66) the
    loopback-gated no-auth mode is accepted on the ingress route alone, and only
    while the webhook host is a loopback literal.
    """
    platforms = default_config.get("platforms")
    if not isinstance(platforms, dict):
        return
    webhook = platforms.get("webhook")
    if not isinstance(webhook, dict):
        return
    extra = webhook.get("extra")
    routes = extra.get("routes") if isinstance(extra, dict) else None
    if not routes:
        return
    if not isinstance(routes, dict):
        raise CompositionError(
            "platforms.webhook.extra.routes must be a mapping of route name -> route"
        )
    for name, route in routes.items():
        secret = route.get("secret") if isinstance(route, dict) else None
        if not isinstance(secret, str) or not secret:
            raise CompositionError(
                f"webhook route {name!r}: 'secret' must be a non-empty string"
            )
        if ingress_route is not None and secret == _INGRESS_NO_AUTH:
            host = str(extra.get("host") or "").strip().lower()
            if name != ingress_route or host not in _LOOPBACK_LITERALS:
                raise CompositionError(
                    f"webhook route {name!r}: the no-auth mode is allowed only on the ingress "
                    f"route {ingress_route!r} with a loopback webhook host"
                )
        profile = route.get("profile") if isinstance(route, dict) else None
        if not isinstance(profile, str) or profile not in served:
            raise CompositionError(
                f"webhook route {name!r}: 'profile' must explicitly bind a served profile "
                f"(one of {sorted(served)})"
            )


_INGRESS_PLUGIN = "nv-ingress"
_INGRESS_NO_AUTH = "INSECURE_NO_AUTH"
_LOOPBACK_LITERALS = frozenset({"127.0.0.1", "localhost", "::1"})
_PLUGIN_SKILL_SEP = ":"


def _ingress_module():
    """The sibling nv-ingress plugin's ``hostrender`` (the single owner of ``ingress:``)."""
    import importlib.util

    path = Path(__file__).resolve().parent.parent / _INGRESS_PLUGIN / "hostrender.py"
    if not path.is_file():
        raise CompositionError(f"spec declares ingress: but the {_INGRESS_PLUGIN} plugin is not installed")
    spec = importlib.util.spec_from_file_location("_nv_ingress_hostrender", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _validate_ingress(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    if "ingress" not in data:
        return None
    try:
        params = _ingress_module().validate(data["ingress"])
    except ValueError as exc:
        raise CompositionError(str(exc)) from exc
    return params


def _render_ingress(default_config: dict[str, Any], params: dict[str, Any], orchestrator_profile: str) -> None:
    """Replace the DEFAULT webhook block with the one loopback, secret-free ingress
    route and enable nv-ingress with its settings (the guard on) on DEFAULT."""
    module = _ingress_module()
    platforms = default_config.setdefault("platforms", {})
    webhook = platforms.get("webhook") if isinstance(platforms.get("webhook"), dict) else {}
    extra = dict(webhook.get("extra") or {}) if isinstance(webhook.get("extra"), dict) else {}
    # The adapter's global secret would sit in the sandbox config; the edge is the only signer.
    extra.pop("secret", None)
    extra.update(host="127.0.0.1", port=params["port"],
                 routes={params["route"]: module.route_block(params)})
    platforms["webhook"] = {**webhook, "enabled": True, "extra": extra}
    _ensure_list_member(default_config, "plugins.enabled", _INGRESS_PLUGIN)
    _set_dotted(default_config, f"plugins.entries.{_INGRESS_PLUGIN}.settings",
                module.plugin_settings(params, orchestrator_profile))


def _forbid_coworker_port_binding(config: dict[str, Any], tname: str) -> None:
    """No coworker profile may enable a port-binding platform.

    In a multiplexer the DEFAULT profile owns the single shared listener and
    serves every profile through ``/p/<profile>/``; a secondary profile that
    binds a host port is always a misconfiguration. Uses core's own
    ``platform_binds_port`` predicate — no vendored port set — so the policy
    tracks core exactly.
    """
    from gateway.config import platform_binds_port

    platforms = config.get("platforms")
    if not isinstance(platforms, dict):
        return
    for pname, block in platforms.items():
        if not isinstance(block, dict) or not block.get("enabled"):
            continue
        extra = block.get("extra")
        # A platform core cannot resolve (not built in, not bundled, not registered) may be a catalog plugin
        # installed later that binds a port (feishu's webhook mode left core in v0.23.6): fail closed.
        try:
            from gateway.config import Platform
            Platform(pname)
        except (ValueError, TypeError):
            raise CompositionError(
                f"coworker {tname!r} enables platform {pname!r}, which core does not know here — "
                f"it may bind a port; only the DEFAULT multiplexer profile owns the shared listener") from None
        # discover=True: a plugin platform is known to the registry only after discovery.
        if platform_binds_port(pname, extra if isinstance(extra, dict) else None, discover=True):
            raise CompositionError(
                f"coworker {tname!r} may not enable port-binding platform {pname!r} — "
                f"only the DEFAULT multiplexer profile owns the shared listener"
            )


def _forbid_coworker_webhook_routes(config: dict[str, Any], tname: str) -> None:
    """Webhook routes belong only on the DEFAULT profile — refuse any on a
    coworker even when the block is disabled.

    ``_forbid_coworker_port_binding`` only fires on an *enabled* platform, so a
    ``webhook`` block with ``enabled: false`` that still carries routes would
    otherwise leak scope. A disabled-but-present route is still a route on the
    wrong profile.
    """
    platforms = config.get("platforms")
    if not isinstance(platforms, dict):
        return
    webhook = platforms.get("webhook")
    if not isinstance(webhook, dict):
        return
    extra = webhook.get("extra")
    if isinstance(extra, dict) and extra.get("routes"):
        raise CompositionError(
            f"coworker {tname!r} may not carry webhook routes — "
            f"routes live only on the DEFAULT profile"
        )


# Per-role model choice (`types.<role>.model`). Model ids are plain identifiers (the same charset
# a deployment's installer accepts for a model id), never a URL, header or credential.
_TYPE_MODEL_KEYS = frozenset({"default", "auxiliary"})
_TYPE_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}$")


def _validate_type_model(tname: str, block: Any) -> Optional[dict[str, str]]:
    """Validate a coworker type's optional ``model`` block::

        model:
          default: <id>     # this role's main model (model.default)
          auxiliary: <id>   # replaces the model of every auxiliary task the role pins

    Absent → ``None`` (the role keeps the fleet's model, today's behaviour). Only the model
    NAME is per role: the provider, endpoint and credential stay the fleet's single route."""
    if block is None:
        return None
    if not isinstance(block, dict) or not block:
        raise CompositionError(
            f"{tname}: 'model' must be a mapping with 'default' and/or 'auxiliary', got {block!r}")
    unknown = sorted(set(block) - _TYPE_MODEL_KEYS)
    if unknown:
        raise CompositionError(
            f"{tname}: 'model' has unknown keys {unknown} (allowed: default, auxiliary; the "
            f"provider, base_url and key are fleet-wide)")
    out: dict[str, str] = {}
    for key, val in block.items():
        if not isinstance(val, str) or not _TYPE_MODEL_ID_RE.fullmatch(val.strip()):
            raise CompositionError(
                f"{tname}: model.{key} must be a model id ([A-Za-z0-9._/:@-]), got {val!r}")
        out[key] = val.strip()
    return out


def _apply_type_model(config: dict[str, Any], tname: str, model: Optional[dict[str, str]]) -> None:
    """Write a role's ``model`` block into its config. ``default`` sets ``model.default``.
    ``auxiliary`` sets ``auxiliary.<task>.model`` for every task the composed config already
    pins a model for (a base spine may pin ``title_generation``); unpinned tasks keep
    riding the main model. An ``auxiliary`` with nothing to replace is refused rather than
    silently ignored."""
    if not model:
        return
    if "default" in model:
        _set_dotted(config, "model.default", model["default"])
    if "auxiliary" in model:
        aux = config.get("auxiliary")
        pinned = [task for task, cfg in (aux.items() if isinstance(aux, dict) else ())
                  if isinstance(cfg, dict) and isinstance(cfg.get("model"), str)
                  and cfg["model"].strip()]
        if not pinned:
            raise CompositionError(
                f"{tname}: model.auxiliary has no pinned auxiliary task to replace; pin one with "
                f"config.auxiliary.<task>.model (e.g. title_generation)")
        for task in pinned:
            aux[task]["model"] = model["auxiliary"]


def _resolve_type(tname: str, tinfo: dict[str, Any], spines: dict[str, Any]) -> dict[str, Any]:
    """Resolve one coworker type's extends chain into concrete artifacts."""
    identity: Any = None
    invariants: list[Any] = []
    context: list[Any] = []
    skills: list[Any] = []
    workflows: list[Any] = []
    overlays: list[Any] = []
    cron_jobs: list[Any] = []
    traits: dict[str, Any] = {}
    config: dict[str, Any] = {}
    mcp: Any = None
    model: Any = None
    # (source, entries) per layer that has the key, in extends order; validated by _resolve_workflow_index.
    index_layers: list[tuple[str, Any]] = []

    def _apply(layer: dict[str, Any], source: str) -> None:
        nonlocal identity, traits, config, mcp, model
        if "workflow_index" in layer:
            index_layers.append((source, layer["workflow_index"]))
        if layer.get("identity") is not None:
            identity = layer["identity"]
        # The per-role model block is leaf-wins like identity: the nearest layer names the model.
        if layer.get("model") is not None:
            model = layer["model"]
        # The mcp block is a whole-declaration leaf-wins layer (like identity),
        # not an append/merge domain: a coworker's own server set replaces a
        # spine's rather than silently unioning across the extends chain.
        if layer.get("mcp") is not None:
            mcp = layer["mcp"]
        invariants.extend(layer.get("invariants") or [])
        context.extend(layer.get("context") or [])
        skills.extend(layer.get("skills") or [])
        workflows.extend(layer.get("workflows") or [])
        overlays.extend(layer.get("overlays") or [])
        # cron_jobs append across the chain (like skills/workflows), NOT deduped:
        # a duplicate job name is a render error resolved in _render_cron_jobs.
        # A non-list container fails closed rather than coercing to [] — a falsey
        # {}/""/0 would otherwise silently drop the fleet's gates on re-render.
        declared_cron_jobs = layer.get("cron_jobs", [])
        if not isinstance(declared_cron_jobs, list):
            raise CompositionError(
                f"{tname}: 'cron_jobs' must be a list, got {type(declared_cron_jobs).__name__}"
            )
        cron_jobs.extend(declared_cron_jobs)
        traits = _deep_merge(traits, layer.get("traits") or {})
        config = _deep_merge(config, layer.get("config") or {})

    for pname in (tinfo.get("extends") or []):
        spine = spines.get(pname)
        if spine is None:
            raise CompositionError(f"{tname}: extends unknown spine {pname!r}")
        _apply(spine, f"spine {pname!r}")
    _apply(tinfo, _INDEX_TYPE_LAYER)

    for tk, tv in traits.items():
        dotted = _TRAIT_DOMAIN.get(tk)
        if dotted is None:
            raise CompositionError(f"{tname}: unsupported trait {tk!r}")
        _set_dotted(config, dotted, tv)

    # Applied here (Phase A), so a bad block fails before any profile is written.
    type_model = _validate_type_model(tname, model)
    _apply_type_model(config, tname, type_model)

    return {
        "identity": identity,
        "invariants": _dedup(invariants),
        "context": _dedup(context),
        "skills": _dedup(skills),
        "workflows": _dedup(workflows),
        "overlays": _dedup(overlays),
        "cron_jobs": cron_jobs,
        "config": config,
        "mcp": mcp,
        "model": type_model,
        "ui_meta": tinfo.get("ui_meta") or {},
        "workflow_index_layers": index_layers,
    }


def _write_yaml(path: Path, data: Any) -> None:
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, default_flow_style=False),
        encoding="utf-8",
    )


def _write_soul(path: Path, name: str, identity: Any, context: list[Any], invariants: list[Any],
                messaging: Optional[str] = None, workflow_index: Optional[dict[str, Any]] = None) -> None:
    lines = [f"# {name}", "", str(identity or ""), ""]
    if context:
        lines.append("## Context")
        lines.extend(f"- {c}" for c in context)
        lines.append("")
    if invariants:
        lines.append("## Invariants")
        lines.extend(f"- {i}" for i in invariants)
        lines.append("")
    if workflow_index is not None:
        lines.extend(_workflow_index_lines(workflow_index))
        lines.append("")
    if messaging:
        lines.extend([messaging, ""])
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


# Workflow index (LOOP-F35 parity with the NanoClaw spine's "## Workflows" + "Uses:" lines): one SOUL row per
# workflow with its "use when" trigger and the role skills it uses, never a body (bodies stay on-demand skills).
# A role opts in by having the key `workflow_index` on its type or one of its spines (`{}` counts); the fleet key
# `workflow_index: required` opts in every role. An opted-in role must index every workflow it has.
_INDEX_TYPE_LAYER = "type"
_WORKFLOW_INDEX_HEADING = "## Workflows"
_WORKFLOW_INDEX_LEAD = ("Before you act on a task, load the workflow that matches it (`skill_view` with its name) "
                        "and follow its steps. When none matches, follow your other instructions.")
_WORKFLOW_INDEX_ENTRY_KEYS = frozenset({"when", "uses"})
_WORKFLOW_INDEX_WHEN_MAX = 300
# Cc: controls incl. CR/LF/TAB/NUL; Cf: zero-width + bidi format chars; Zl/Zp: Unicode line/paragraph separators.
_WORKFLOW_INDEX_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _workflow_index_required(data: dict[str, Any]) -> bool:
    if "workflow_index" not in data:
        return False
    if data["workflow_index"] != "required":
        raise CompositionError(f"workflow_index must be 'required' (or absent), got {data['workflow_index']!r}")
    return True


def _index_when(where: str, when: Any) -> str:
    if not isinstance(when, str):
        raise CompositionError(f"{where}: 'when' must be a non-empty string")
    # Checked on the raw text: a strip() would hide a leading/trailing separator from the check.
    bad = sorted({f"U+{ord(ch):04X}" for ch in when
                  if ch == "`" or unicodedata.category(ch) in _WORKFLOW_INDEX_BAD_CATEGORIES})
    if bad:
        raise CompositionError(f"{where}: 'when' has a backtick, control, format or line-separator character "
                               f"({', '.join(bad)})")
    when = when.strip().rstrip(".").rstrip()  # the row adds its own full stop
    if not when:
        raise CompositionError(f"{where}: 'when' must be a non-empty string")
    if len(when) > _WORKFLOW_INDEX_WHEN_MAX:
        raise CompositionError(f"{where}: 'when' is longer than {_WORKFLOW_INDEX_WHEN_MAX} characters")
    return when


def _index_entry(tname: str, source: str, workflow: Any, entry: Any) -> tuple[str, str, list[str]]:
    """Shape-check one workflow_index entry (every declared entry, applied or not). Returns (workflow, when, uses)."""
    workflow = _safe_name("workflow_index workflow", workflow)
    where = f"{tname}: {source} workflow_index[{workflow!r}]"
    if not isinstance(entry, dict):
        raise CompositionError(f"{where} must be a mapping with 'when' and 'uses'")
    keys = set(entry)
    if keys != _WORKFLOW_INDEX_ENTRY_KEYS:
        raise CompositionError(f"{where} must have exactly the keys 'when' and 'uses' (missing "
                               f"{sorted(_WORKFLOW_INDEX_ENTRY_KEYS - keys)}, unknown "
                               f"{sorted(str(k) for k in keys - _WORKFLOW_INDEX_ENTRY_KEYS)})")
    uses = entry["uses"]
    if not isinstance(uses, list) or not all(isinstance(u, str) for u in uses):
        raise CompositionError(f"{where}: 'uses' must be a list of skill names ([] when it uses none)")
    return workflow, _index_when(where, entry["when"]), list(dict.fromkeys(uses))


def _index_layer(tname: str, source: str, entries: Any) -> list[tuple[str, str, list[str]]]:
    """Shape-check one layer's workflow_index (a mapping of workflow -> {when, uses})."""
    if not isinstance(entries, dict):
        raise CompositionError(f"{tname}: {source} workflow_index must be a mapping of workflow -> "
                               f"{{when, uses}}, got {type(entries).__name__}")
    return [_index_entry(tname, source, key, entry) for key, entry in entries.items()]


def _check_spine_indexes(spines: dict[str, Any]) -> None:
    """Phase A: every spine's workflow_index is well formed, whether or not a type extends that spine."""
    for sname, spine in spines.items():
        if isinstance(spine, dict) and "workflow_index" in spine:
            _index_layer("spec", f"spine {sname!r}", spine["workflow_index"])


def _resolve_workflow_index(tname: str, resolved: dict[str, Any], required: bool) -> Optional[dict[str, Any]]:
    """Phase A: the role's index rows (installed names), or None when the role has not opted in.

    A spine entry applies only where the role has that workflow; a type entry for a workflow the role does not
    have is an error. The nearest layer wins per workflow. Every `uses` member must be one of the role's skills."""
    layers = resolved.pop("workflow_index_layers", [])
    if not layers and not required:
        return None
    workflows = [str(w) for w in resolved["workflows"]]
    merged: dict[str, tuple[str, list[str]]] = {}
    for source, entries in layers:
        for workflow, when, uses in _index_layer(tname, source, entries):
            if workflow in workflows:
                merged[workflow] = (when, uses)
            elif source == _INDEX_TYPE_LAYER:
                raise CompositionError(f"{tname}: workflow_index names {workflow!r}, which is not one of its workflows")
    missing = [w for w in workflows if w not in merged]
    if missing:
        raise CompositionError(f"{tname}: workflow_index has no entry for workflow(s) {missing} (every workflow "
                               f"of a role with a workflow index needs a 'when' and 'uses' entry)")
    role_skills = [str(s) for s in resolved["skills"]]
    rows = []
    for workflow in workflows:
        when, uses = merged[workflow]
        unknown = [u for u in uses if u not in role_skills]
        if unknown:
            raise CompositionError(f"{tname}: workflow {workflow!r} uses {unknown}, which are not among its skills")
        rows.append({"workflow": workflow, "when": when, "uses": [_installed_skill_name(u) for u in uses]})
    used = {u for row in rows for u in row["uses"]}
    others = [n for n in (_installed_skill_name(s) for s in role_skills) if n not in used]
    return {"rows": rows, "other_skills": others}


def _workflow_index_lines(index: dict[str, Any]) -> list[str]:
    if not index["rows"]:
        skills = ", ".join(f"`{s}`" for s in index["other_skills"])
        return [_WORKFLOW_INDEX_HEADING, "",
                f"This role has no workflow. Its skills: {skills}." if skills else "This role has no workflow and no skill."]
    lines = [_WORKFLOW_INDEX_HEADING, "", _WORKFLOW_INDEX_LEAD, ""]
    for row in index["rows"]:
        uses = ", ".join(f"`{u}`" for u in row["uses"]) or "no other skill"
        lines.append(f"- `{row['workflow']}`: use when {row['when']}. Uses: {uses}.")
    if index["other_skills"]:
        lines.extend(["", "Other skills on this role: " + ", ".join(f"`{s}`" for s in index["other_skills"]) + "."])
    return lines


def _soul_char_cap(tname: str, config: dict[str, Any]) -> int:
    """The longest SOUL.md the runtime loader keeps whole for this role on any model: the role config's
    ``context_file_max_chars`` when it sets one the loader uses (a number over 0), else the loader's floor (its
    window-based cap is never lower). The preview's own load reads the compose host's config.yaml, not the role's,
    so it cannot stand in for this limit."""
    from agent.prompt_builder import CONTEXT_FILE_MAX_CHARS

    val = config.get("context_file_max_chars")
    if not (isinstance(val, (int, float)) and val > 0):
        return CONTEXT_FILE_MAX_CHARS
    if isinstance(val, float) and not math.isfinite(val):
        raise CompositionError(f"{tname}: context_file_max_chars must be a finite number, got {val!r}")
    return int(val)


def _check_soul_preview(tname: str, resolved: dict[str, Any], messaging: Optional[str]) -> None:
    """Phase A: write this role's SOUL.md (with its distribution manifest) to a scratch dir and load it with the
    runtime loader. Its injection scanner blocks a distribution-owned SOUL.md whole, it truncates a long one and it
    strips a legacy messaging section, so the loaded text must be the written file, whole and unchanged: anything
    else is an error here, not a silent gap in the prompt. (An exact match, not a search for the index text: a copy
    of that text elsewhere in the file must not stand in for a section the loader dropped.) The file must also fit
    the role's own cap (_soul_char_cap): the scratch load truncates by the compose host's config, not the role's."""
    index = resolved.get("workflow_index")
    if index is None:
        return
    from agent.prompt_builder import load_soul_md

    cap = _soul_char_cap(tname, resolved["config"])
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        _write_soul(home / "SOUL.md", tname, resolved["identity"], resolved["context"], resolved["invariants"],
                    messaging, index)
        _write_distribution(home, tname, "SOUL preview")
        written = (home / "SOUL.md").read_text(encoding="utf-8-sig").strip()
        loaded = load_soul_md(home_override=home)
    if len(written) > cap:
        raise CompositionError(f"{tname}: SOUL.md is {len(written)} characters, over the {cap} the runtime loader "
                               f"keeps whole for this role (its config's context_file_max_chars, else the loader's "
                               f"floor); shorten it")
    if loaded != written:
        raise CompositionError(f"{tname}: the SOUL.md loader does not deliver this SOUL.md whole (its injection "
                               f"scanner blocked it, it was truncated or a section was stripped); shorten or reword it")


def _installed_skill_name(ref: str) -> str:
    """The skills/<name> dir a role skill installs as (`<plugin>:<skill>` installs as `<skill>`)."""
    return ref.partition(_PLUGIN_SKILL_SEP)[2] if _PLUGIN_SKILL_SEP in ref else ref


# Must NOT be tools/bot_mode_probe._PROTOCOL_HEADING ("## Messaging other agents"): Hermes >= 0.22.5 strips that
# section from SOUL.md at load (agent/prompt_builder.load_soul_md -> strip_legacy_protocol, through the next H2 or the
# end of the file), which dropped this whole section, "where your tools run" included. The core Bot Mode section is
# injected only into a "Bot Chat" session and no longer looks at SOUL.md, so the old heading suppressed nothing.
# In a "Bot Chat" session Hermes therefore still adds its own roster (every profile, "DM any of them"), next to this
# section; turning it off is the agent setting `bot_mode_protocol` (agent/agent_init.py), a separate fleet-spec
# change.
_MESSAGING_HEADING = "## Your team and where your tools run"


def _fleet_messaging_section(tname: str, data: dict[str, Any], orchestrator: str) -> Optional[str]:
    """``messaging_section: wired`` (opt-in, fleet spec): a fleet-accurate messaging section for ``tname``'s SOUL.

    Names only the WIRED teammates (spec ``wires``, undirected; nv-fleet-gates refuses message_agent to anyone
    else), never the machine's root profile, routes every other hand-off through the orchestrator, keeps the
    message_agent mechanics the core section would have taught, and says where this coworker's tools run: the
    orchestrator is the serve/gateway launch profile, so its chats run tools in its own sandbox; every other
    coworker's direct chats are tool-less by design (ISO-F10.a) and its tool work runs as kanban tasks the
    orchestrator assigns. Absent/false: nothing is rendered (the core section applies)."""
    mode = data.get("messaging_section")
    if mode in (None, False, ""):
        return None
    if mode != "wired":
        raise CompositionError(f"messaging_section must be 'wired' (or absent), got {mode!r}")
    types = data.get("types") or {}
    peers: set[str] = set()
    for edge in data.get("wires") or []:
        if not (isinstance(edge, (list, tuple)) and len(edge) == 2):
            raise CompositionError(f"wires entry must be a [from, to] pair: {edge!r}")
        a, b = (str(x) for x in edge)
        if tname in (a, b) and a != b:
            peers.add(b if a == tname else a)
    project = str(data.get("project") or "fleet")
    default = str(data.get("default_profile") or "default")
    ingress_hint = data.get("messaging_section_ingress_hint")
    if ingress_hint is not None and (not isinstance(ingress_hint, str) or not ingress_hint.strip()
                                     or any(c in ingress_hint for c in '"\n\r\x00')):
        raise CompositionError("messaging_section_ingress_hint must be a one-line string without double quotes, "
                               f"got {ingress_hint!r}")
    hint = f", or {ingress_hint.strip()}" if ingress_hint else ""

    def _line(name: str) -> str:
        ui = (types.get(name) or {}).get("ui_meta") or {}
        role = " — ".join(str(x) for x in (ui.get("title"), ui.get("description")) if x)
        return f"- `@{name}`" + (f" — {role}" if role else "")

    # The team = the spec's coworker types. An installer that cuts the spec to the enabled roles before compose
    # keeps this list to exactly the coworkers live today; it grows by itself as roles are enabled.
    others = sorted(t for t in types if t not in (tname, default) and t not in peers)
    lines = [_MESSAGING_HEADING,
             f"You are `@{tname}`. Your team is exactly the coworkers below; nobody else is a teammate.",
             "You can message these directly (`message_agent`; the fleet gate refuses anyone else):"]
    lines.extend(_line(p) for p in sorted(peers))
    if not peers:
        lines.append("- (none)")
    if others:
        lines.append(f"These you reach ONLY through `@{orchestrator}` (ask it to hand the work over as a kanban task):")
        lines.extend(_line(o) for o in others)
    lines.append("`@hermes` is this machine's root management profile, not a coworker: never list it as a "
                 "teammate and never message it.")
    lines.append("`message_agent` is fire-and-forget and only for wired teammates: compose your own message (say what "
                 "you need; never forward the user's words verbatim), send it and finish your turn; the reply arrives "
                 "later as a completion notification that wakes you, and you relay it, naming who replied. Never "
                 "ping-pong acknowledgements. Hand-offs of WORK go through the orchestrator's kanban board.")
    if tname == orchestrator:
        lines.append(f"Where your tools run: in your own OpenShell sandbox `{project}-{tname}`, also from Desktop "
                     "and Slack chats (this gateway runs as you). You hand work to the others as kanban tasks.")
    else:
        lines.append("Where your tools run: NOT in direct chats. In a Desktop or Bot Chat conversation you have NO "
                     "tools (the fleet gate refuses every tool call there by design, ISO-F10.a): no repos, builds, "
                     "web, code or schedules. Say plainly: \"In this chat I can discuss and plan only. For real work "
                     f"(reading code, commenting a plan on an issue), ask @{orchestrator} to hand it to me{hint}.\" "
                     f"Your tool work runs only in kanban tasks `@{orchestrator}` assigns you, in your own "
                     f"OpenShell sandbox `{project}-{tname}`.")
    return "\n".join(lines)


def _write_distribution(pdir: Path, name: str, description: str) -> None:
    _write_yaml(pdir / "distribution.yaml", {
        "name": name,
        "version": "0.1.0",
        "description": description,
        "distribution_owned": list(_DIST_OWNED),
    })


def _write_common(pdir: Path) -> None:
    (pdir / "mcp.json").write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")
    (pdir / ".env.template").write_text(_ENV_TEMPLATE_BODY, encoding="utf-8")
    (pdir / "cron").mkdir(exist_ok=True)


# Keys a cron_jobs declaration may carry. An unknown key fails closed: a
# misspelled 'script' would otherwise be silently dropped and render a pre-task
# gate that never gates.
_CRON_JOB_KEYS = frozenset(
    {
        "name", "schedule", "prompt", "script", "monitor", "monitor_url", "monitor_script",
        "no_agent",
        # skill-backed jobs (optionally Bot-Chat-delivered), mirroring native create_job
        "skill", "skills", "deliver",
    }
)


def _normalize_monitor(name: str, decl: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Resolve the model-facing ``monitor`` alias into the stored
    ``(monitor_script, monitor_url)`` pair, mirroring
    ``tools/cronjob_tools.py:_split_monitor_arg``: an ``http(s)://`` value is a
    URL source, anything else is a script path. An explicit ``monitor_url`` /
    ``monitor_script`` in the declaration passes through unchanged. Declaring
    the alias alongside an explicit field, or two explicit sources, is ambiguous
    and rejected. Each returned member is ``None`` or a non-empty string."""
    monitor = decl.get("monitor")
    explicit_script = decl.get("monitor_script")
    explicit_url = decl.get("monitor_url")
    if monitor is not None and (explicit_script is not None or explicit_url is not None):
        raise CompositionError(
            f"cron job {name!r}: declare either 'monitor' or an explicit "
            "monitor_url/monitor_script, not both"
        )
    if monitor is not None:
        if not isinstance(monitor, str):
            raise CompositionError(f"cron job {name!r}: 'monitor' must be a string")
        value = monitor.strip()
        if not value:
            return None, None
        if value.lower().startswith(("http://", "https://")):
            return None, value
        return value, None

    def _clean(raw: Any, field: str) -> Optional[str]:
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise CompositionError(f"cron job {name!r}: {field!r} must be a string")
        return raw.strip() or None

    return _clean(explicit_script, "monitor_script"), _clean(explicit_url, "monitor_url")


# health: allow CC -- mirrors cron.jobs._validate_job_mode_invariants branch for branch, so a rendered job is never a shape the scheduler auto-pauses
def _build_cron_job(profile: str, decl: Any) -> dict[str, Any]:
    """Render one declared cron job into the persisted record ``cron.jobs`` loads.

    A deterministic ``id`` (uuid5 of profile+name, never uuid4) and the parsed
    dict ``schedule`` keep an unchanged distribution byte-identical on re-render;
    no now-based field is written (the scheduler's due-scan recovers
    ``next_run_at`` for cron/interval jobs). Fail-closed on a malformed
    declaration, and execution-mode invariants mirror
    ``cron/jobs.py:_validate_job_mode_invariants`` so a rendered job can never be
    a shape the runtime would silently auto-pause or mis-gate."""
    from cron.jobs import _normalize_skill_list, compute_next_run, parse_schedule

    if not isinstance(decl, dict):
        raise CompositionError(
            f"{profile}: each cron_jobs entry must be a mapping, got {type(decl).__name__}"
        )
    unknown = set(decl) - _CRON_JOB_KEYS
    if unknown:
        raise CompositionError(
            f"{profile}: cron job has unknown key(s): "
            f"{', '.join(sorted(repr(k) for k in unknown))}; "
            f"supported: {', '.join(sorted(_CRON_JOB_KEYS))}"
        )
    name = decl.get("name")
    if not isinstance(name, str) or not name.strip():
        raise CompositionError(
            f"{profile}: cron job 'name' must be a non-empty string, got {name!r}"
        )
    raw_schedule = decl.get("schedule")
    if not isinstance(raw_schedule, str) or not raw_schedule.strip():
        raise CompositionError(
            f"{profile}: cron job {name!r} 'schedule' must be a non-empty string"
        )
    raw_schedule = raw_schedule.strip()
    # A relative one-shot ("in 30m") parses to a run_at computed from the current
    # time (cron/jobs.py:1090-1103), which is non-deterministic across renders; a
    # git-versioned distribution carries only recurring or absolute schedules.
    if raw_schedule.lower().startswith("in "):
        raise CompositionError(
            f"{profile}: cron job {name!r}: relative one-shot schedule {raw_schedule!r} is "
            "not deterministic in a rendered distribution (its run_at is computed from "
            "render time); use a recurring cron/interval schedule"
        )
    try:
        schedule = parse_schedule(raw_schedule)
    except ValueError as exc:
        raise CompositionError(
            f"{profile}: cron job {name!r} has an invalid schedule {raw_schedule!r}: {exc}"
        ) from exc
    if schedule.get("kind") == "once":
        # An absolute one-shot must be timezone-qualified: parse_schedule anchors
        # a naive timestamp to the compositor's active timezone, so its run_at
        # would differ across hosts — breaking the host-independent render.
        try:
            declared_dt = datetime.fromisoformat(raw_schedule)
        except ValueError:
            declared_dt = None
        if declared_dt is None or declared_dt.tzinfo is None:
            raise CompositionError(
                f"{profile}: cron job {name!r}: absolute one-shot schedule {raw_schedule!r} must "
                "include a timezone offset (or 'Z') — a naive timestamp is anchored to the "
                "compositor's timezone and would not render identically across hosts"
            )
        # Native create_job rejects a one-shot whose run_at is already past the
        # scheduler's grace window: compute_next_run returns None and the due-scan
        # would never fire it, leaving a scheduled-but-dead record
        # (cron/jobs.py:2378-2390). Mirror that check so the render cannot admit a
        # job the runtime refuses. A future one-shot returns its fixed declared
        # run_at, so accepted output stays byte-identical across renders.
        if compute_next_run(schedule) is None:
            raise CompositionError(
                f"{profile}: cron job {name!r}: absolute one-shot schedule {raw_schedule!r} "
                "is already in the past (outside the scheduler's grace window) and would "
                "never fire; native create_job rejects it"
            )

    script = decl.get("script")
    if script is not None:
        if not isinstance(script, str) or not script.strip():
            raise CompositionError(
                f"{profile}: cron job {name!r} 'script' must be a non-empty string"
            )
        script = script.strip()
    prompt = decl.get("prompt")
    if prompt is not None and not isinstance(prompt, str):
        raise CompositionError(
            f"{profile}: cron job {name!r} 'prompt' must be a string, got {type(prompt).__name__}"
        )
    has_prompt = isinstance(prompt, str) and bool(prompt.strip())
    # skill-backed job (optionally Bot-Chat-delivered): mirror native create_job's
    # persisted shape (_normalize_skill_list cron/jobs.py:500-514; skills/skill
    # :2395-2397; deliver :2432) so a rendered skill-backed cron loads and fires like a
    # runtime one. Validate on KEY PRESENCE and fail closed: a declared-but-null or blank
    # value is an operator error, not "absent" — rejecting it (rather than letting a
    # value-based .get() and _normalize_skill_list silently drop it) keeps the render honest.
    raw_skill = None
    if "skill" in decl:
        raw_skill = decl["skill"]
        if not isinstance(raw_skill, str) or not raw_skill.strip():
            raise CompositionError(
                f"{profile}: cron job {name!r}: 'skill' must be a non-empty string, got {raw_skill!r}"
            )
    raw_skills = None
    if "skills" in decl:
        raw_skills = decl["skills"]
        if isinstance(raw_skills, str):
            if not raw_skills.strip():
                raise CompositionError(
                    f"{profile}: cron job {name!r}: 'skills' must be a non-empty string or a list of non-empty strings"
                )
        elif isinstance(raw_skills, list):
            if not raw_skills:
                raise CompositionError(
                    f"{profile}: cron job {name!r}: 'skills' must be a non-empty string or a non-empty list of non-empty strings"
                )
            for item in raw_skills:
                if not isinstance(item, str) or not item.strip():
                    raise CompositionError(
                        f"{profile}: cron job {name!r}: every 'skills' entry must be a non-empty string, got {item!r}"
                    )
        else:
            raise CompositionError(
                f"{profile}: cron job {name!r}: 'skills' must be a string or a list of strings, "
                f"got {type(raw_skills).__name__}"
            )
    skills = _normalize_skill_list(raw_skill, raw_skills)
    deliver = None
    if "deliver" in decl:
        # validate the shape but store verbatim — native create_job persists deliver
        # exactly as given (cron/jobs.py:2432) and applies no strip.
        deliver = decl["deliver"]
        if not isinstance(deliver, str) or not deliver.strip():
            raise CompositionError(
                f"{profile}: cron job {name!r}: 'deliver' must be a non-empty string, got {deliver!r}"
            )
    # A skill-backed agent job is a valid payload on its own — the skill drives the turn —
    # matching native create_job, which accepts skills with no prompt/script.
    if not (has_prompt or script or skills):
        raise CompositionError(
            f"{profile}: cron job {name!r} needs a prompt, a script, or a skill (an empty payload has nothing to run)"
        )
    monitor_script, monitor_url = _normalize_monitor(name, decl)
    # 'false'/'0' are truthy strings, so a bare bool() would flip an intended
    # off to on; require an actual boolean (fail closed).
    raw_no_agent = decl.get("no_agent", False)
    if not isinstance(raw_no_agent, bool):
        raise CompositionError(
            f"{profile}: cron job {name!r}: 'no_agent' must be a boolean, got {type(raw_no_agent).__name__}"
        )
    no_agent = raw_no_agent

    # Execution-mode invariants (cron/jobs.py:2192-2204): a rendered job must be a
    # shape the runtime accepts, else it is silently auto-paused or mis-gated.
    if monitor_script and monitor_url:
        raise CompositionError(
            f"{profile}: cron job {name!r}: monitor_script and monitor_url are mutually exclusive"
        )
    if (monitor_script or monitor_url) and no_agent:
        raise CompositionError(
            f"{profile}: cron job {name!r}: a monitor gate cannot be combined with no_agent "
            "(a monitor job suppresses or wakes the agent)"
        )
    if no_agent and not script:
        raise CompositionError(
            f"{profile}: cron job {name!r}: no_agent requires a script (the script is the job)"
        )

    job: dict[str, Any] = {
        "id": uuid.uuid5(uuid.NAMESPACE_URL, f"{_SELF_PLUGIN}:{profile}:{name}").hex[:12],
        "name": name,
        "schedule": schedule,
    }
    # A one-shot carries a finite repeat budget, matching native create_job
    # (cron/jobs.py:2307-2309); a recurring job defaults to forever when omitted.
    if schedule.get("kind") == "once":
        job["repeat"] = {"times": 1, "completed": 0}
    if has_prompt:
        job["prompt"] = prompt
    if script:
        job["script"] = script
    if monitor_script:
        job["monitor_script"] = monitor_script
    if monitor_url:
        job["monitor_url"] = monitor_url
    if no_agent:
        job["no_agent"] = True
    # Emit skills/deliver only when declared, so a job without them renders byte-identically
    # (an unchanged distribution must re-render identically). skill is the legacy singular
    # alias native create_job also persists (cron/jobs.py:2395-2397).
    if skills:
        job["skills"] = skills
        job["skill"] = skills[0]
    if deliver:
        job["deliver"] = deliver
    return job


def _render_cron_jobs(cron_dir: Path, profile: str, cron_jobs: list[Any]) -> None:
    """Serialize a coworker type's resolved cron_jobs to ``<profile>/cron/jobs.json``
    in the canonical ``{"jobs": [...]}`` shape ``load_jobs`` consumes. A duplicate
    job name across the resolved extends chain is a render error — job identity
    must be unambiguous, and names are compared case-insensitively because the
    runtime resolves a job reference that way (``cron/jobs.py`` ``resolve_job_ref``
    lower-cases both sides and raises ``AmbiguousJobReference`` on >1 match). The
    file is written unconditionally (an empty declaration
    renders ``{"jobs": []}``) so re-rendering into a persistent, git-tracked output
    tree clears a job removed from the spec instead of leaving a stale record that
    ``profile update`` would then redeploy."""
    jobs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for decl in cron_jobs:
        job = _build_cron_job(profile, decl)
        name_key = job["name"].lower()
        if name_key in seen:
            raise CompositionError(
                f"{profile}: duplicate cron job name {job['name']!r} across the extends chain "
                "(names are matched case-insensitively by the runtime)"
            )
        seen.add(name_key)
        jobs.append(job)
    (cron_dir / "jobs.json").write_text(
        json.dumps({"jobs": jobs}, indent=2) + "\n", encoding="utf-8"
    )


def _load_overlays(tname: str, names: list[Any], overlays_root: Path, workflows: list[Any]) -> list[dict[str, Any]]:
    """Phase A: load and check every overlay a role names. A missing or malformed file, or a target workflow the
    role does not have or an empty body when the overlay selects it, is an error (each used to splice nothing,
    silently). An `applies-to` may name roles of other fleets (a shared overlay file): those simply select nobody
    here."""
    out = []
    for name in names:
        name = _safe_name("overlay", name)
        src = _safe_join(overlays_root, f"{name}.yaml")
        if not src.is_file():
            raise CompositionError(f"{tname}: overlay {name!r} has no file at {src}")
        ov = yaml.safe_load(src.read_text(encoding="utf-8-sig"))
        if not isinstance(ov, dict):
            raise CompositionError(f"{tname}: overlay {name!r} must be a mapping")
        applies = ov.get("applies-to")
        if not isinstance(applies, list) or not applies or not all(isinstance(a, str) for a in applies):
            raise CompositionError(f"{tname}: overlay {name!r}: 'applies-to' must be a non-empty list of role names")
        target = ov.get("target-workflow")
        if not isinstance(target, str):
            raise CompositionError(f"{tname}: overlay {name!r}: 'target-workflow' must be a workflow name")
        body = ov.get("body")
        if not isinstance(body, str):
            raise CompositionError(f"{tname}: overlay {name!r}: 'body' must be a string")
        if tname in applies and not body.strip():
            raise CompositionError(f"{tname}: overlay {name!r}: 'body' must not be empty for a role it selects "
                                   f"(an empty body splices nothing)")
        if tname in applies and target not in [str(w) for w in workflows]:
            raise CompositionError(f"{tname}: overlay {name!r} targets workflow {target!r}, "
                                   f"which is not one of its workflows")
        out.append(ov)
    return out


def _check_frontmatter_name(tname: str, ref: Any, name: str, src: Path) -> None:
    """An indexed role's skill/workflow: frontmatter `name` absent or equal to the install name, so the index names
    what the agent's skill list shows."""
    from agent.skill_utils import parse_frontmatter

    declared = parse_frontmatter(src.read_text(encoding="utf-8-sig"))[0].get("name", name)
    if declared != name:
        raise CompositionError(f"{tname}: {ref!r} installs as skills/{name} but its SKILL.md frontmatter name is "
                               f"{declared!r}; the workflow index would name a skill the agent does not list")


def _validate_role_sources(tname: str, resolved: dict[str, Any], skills_root: Path, workflows_root: Path,
                           overlays_root: Path) -> None:
    """Phase A, before any profile is written: every skill and workflow source exists, no two install into the
    same skills/<name> dir, and every overlay is well formed. An indexed role's skills and workflows must also
    carry their install name (or none) as frontmatter `name`, so the SOUL index names what skill_view loads."""
    installed: dict[str, str] = {}
    sources: list[tuple[str, Path]] = []
    for skill in resolved["skills"]:
        if isinstance(skill, str) and _PLUGIN_SKILL_SEP in skill:
            name, src_dir = _plugin_skill_dir(tname, skill)
            src = src_dir / "SKILL.md"
        else:
            name = _safe_name("skill", skill)
            src = _safe_join(skills_root, name, "SKILL.md")
            if not src.is_file():
                raise CompositionError(f"{tname}: skill {name!r} has no SKILL.md at {src}")
        sources.append((name, src))
    for workflow in resolved["workflows"]:
        name = _safe_name("workflow", workflow)
        src = _safe_join(workflows_root, name, "SKILL.md")
        if not src.is_file():
            raise CompositionError(f"{tname}: workflow {name!r} has no SKILL.md at {src}")
        sources.append((name, src))
    for (name, src), ref in zip(sources, [*resolved["skills"], *resolved["workflows"]]):
        if name in installed:
            raise CompositionError(f"{tname}: {ref!r} and {installed[name]!r} both install as skills/{name}")
        installed[name] = str(ref)
        if resolved.get("workflow_index") is not None:
            _check_frontmatter_name(tname, ref, name, src)
    _load_overlays(tname, resolved["overlays"], overlays_root, resolved["workflows"])


def _splice_overlays(body: str, workflow: str, tname: str, overlays: list[dict[str, Any]]) -> str:
    applicable = [
        ov for ov in overlays
        if ov.get("target-workflow") == workflow and tname in (ov.get("applies-to") or [])
    ]
    splice = "\n".join(str(ov.get("body", "")) for ov in applicable if ov.get("body"))
    trailing_nl = body.endswith("\n")
    if _OVERLAY_SPLICE_MARKER in body:
        kept = []
        for line in body.splitlines():
            if _OVERLAY_SPLICE_MARKER in line:
                if splice:
                    kept.append(splice)
            else:
                kept.append(line)
        result = "\n".join(kept)
    else:
        result = body + (("\n" + splice) if splice else "")
    if trailing_nl and not result.endswith("\n"):
        result += "\n"
    return result


def _render_coworker(pdir: Path, tname: str, resolved: dict[str, Any],
                     skills_root: Path, workflows_root: Path, overlays_root: Path,
                     messaging: Optional[str] = None) -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    _write_soul(pdir / "SOUL.md", tname, resolved["identity"],
                resolved["context"], resolved["invariants"], messaging, resolved.get("workflow_index"))
    _write_yaml(pdir / "config.yaml", resolved["config"])
    _write_common(pdir)
    _render_cron_jobs(pdir / "cron", tname, resolved["cron_jobs"])

    skills_dir = pdir / "skills"
    skills_dir.mkdir(exist_ok=True)
    for skill in resolved["skills"]:
        if isinstance(skill, str) and _PLUGIN_SKILL_SEP in skill:
            _copy_plugin_skill(skills_dir, tname, skill)
            continue
        skill = _safe_name("skill", skill)
        src = _safe_join(skills_root, skill, "SKILL.md")
        if not src.is_file():
            raise CompositionError(f"{tname}: skill {skill!r} has no SKILL.md at {src}")
        dest = skills_dir / skill
        dest.mkdir(exist_ok=True)
        body = src.read_text(encoding="utf-8-sig")
        (dest / "SKILL.md").write_text(body, encoding="utf-8")
        _copy_skill_files(src.parent, dest, tname, skill)

    overlays = _load_overlays(tname, resolved["overlays"], overlays_root, resolved["workflows"])
    for workflow in resolved["workflows"]:
        workflow = _safe_name("workflow", workflow)
        src = _safe_join(workflows_root, workflow, "SKILL.md")
        if not src.is_file():
            raise CompositionError(f"{tname}: workflow {workflow!r} has no SKILL.md at {src}")
        body = _splice_overlays(src.read_text(encoding="utf-8-sig"), workflow, tname, overlays)
        dest = skills_dir / workflow
        dest.mkdir(exist_ok=True)
        (dest / "SKILL.md").write_text(body, encoding="utf-8")

    sb_dir = pdir / "skill-bundles"
    sb_dir.mkdir(exist_ok=True)
    primary = str(resolved["workflows"][0]) if resolved["workflows"] else ""
    _write_yaml(sb_dir / f"{tname}.yaml", {
        "skills": list(resolved["workflows"]),
        "instruction": f"Run the {primary} workflow anchored for the {tname} coworker.",
    })

    _write_distribution(pdir, tname, f"Composed Hermes coworker profile: {tname}")


def _copy_skill_files(src_dir: Path, dest: Path, tname: str, skill: str) -> None:
    """Copy a spec skill's bundled files (e.g. ``scripts/``) beside its SKILL.md, in sorted
    order so the render is deterministic. A symlink among the bundled files fails the render:
    following it could pull a file from outside the spec tree into a distribution (SKILL.md
    itself is already confined to the spec tree by ``_safe_join``)."""
    for path in sorted(src_dir.rglob("*")):
        rel = path.relative_to(src_dir)
        if "__pycache__" in rel.parts or rel == Path("SKILL.md"):
            continue
        if path.is_symlink():
            raise CompositionError(f"{tname}: skill {skill!r} contains a symlink at {rel}")
        if path.is_file():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())


def _plugin_skill_dir(tname: str, ref: str) -> tuple[str, Path]:
    """``<plugin>:<skill>`` -> (install name, the plugin's ``skills/<skill>/`` dir), checked."""
    plugin, _, name = ref.partition(_PLUGIN_SKILL_SEP)
    if plugin != _INGRESS_PLUGIN:
        raise CompositionError(f"{tname}: plugin skill {ref!r} — only {_INGRESS_PLUGIN}: skills are supported")
    name = _safe_name("skill", name)
    src_dir = Path(__file__).resolve().parent.parent / plugin / "skills" / name
    if not (src_dir / "SKILL.md").is_file():
        raise CompositionError(f"{tname}: plugin skill {ref!r} has no SKILL.md at {src_dir}")
    return name, src_dir


def _copy_plugin_skill(skills_dir: Path, tname: str, ref: str) -> None:
    """``<plugin>:<skill>`` copies that plugin's whole ``skills/<skill>/`` dir (scripts
    included), so the worker gets the script through the ssh skill sync."""
    name, src_dir = _plugin_skill_dir(tname, ref)
    for src in sorted(src_dir.rglob("*")):
        if not src.is_file() or "__pycache__" in src.parts:
            continue
        dest = skills_dir / name / src.relative_to(src_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())


def _render_route_scripts(pdir: Path) -> None:
    """Materialize the webhook route scripts into the DEFAULT profile's scripts/.

    On install they land in $HERMES_HOME/scripts/, where the webhook adapter's
    resolver looks them up by the `script:` name declared on a route. They are
    inert unless a rendered route references them.
    """
    src_dir = Path(__file__).resolve().parent / "route_scripts"
    scripts_dir = pdir / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    for script in _ROUTE_SCRIPTS:
        text = (src_dir / script).read_text(encoding="utf-8-sig")
        (scripts_dir / script).write_text(text, encoding="utf-8")


def _render_bound_route_scripts(out_root: Path, default_config: dict[str, Any],
                                default_profile: str) -> None:
    """Also materialize each CI-gated route's script into its BOUND profile's scripts/.

    The webhook adapter runs a route script inside the bound profile's scope
    (gateway/platforms/webhook.py ``_handle_webhook`` -> ``_profile_scope``), so the
    resolver looks under that profile's $HERMES_HOME/scripts/, not the DEFAULT's.
    """
    extra = _get_dotted(default_config, "platforms.webhook.extra")
    routes = extra.get("routes") if isinstance(extra, dict) else None
    if not isinstance(routes, dict):
        return
    src_dir = Path(__file__).resolve().parent / "route_scripts"
    for route in routes.values():
        script = route.get("script") if isinstance(route, dict) else None
        profile = route.get("profile") if isinstance(route, dict) else None
        if script not in _ROUTE_SCRIPTS or not isinstance(profile, str) or profile == default_profile:
            continue
        scripts_dir = out_root / profile / "scripts"
        scripts_dir.mkdir(exist_ok=True)
        text = (src_dir / script).read_text(encoding="utf-8-sig")
        (scripts_dir / script).write_text(text, encoding="utf-8")


def _render_ingress_script(pdir: Path) -> None:
    src = Path(__file__).resolve().parent.parent / _INGRESS_PLUGIN / "route_scripts" / "ingress_stage.py"
    text = src.read_text(encoding="utf-8-sig")
    (pdir / "scripts" / src.name).write_text(text, encoding="utf-8")


def _render_default(pdir: Path, name: str, config: dict[str, Any]) -> None:
    pdir.mkdir(parents=True, exist_ok=True)
    _write_soul(pdir / "SOUL.md", name, "Multiplexer profile for the Bot-Mode gateway.", [], [])
    _write_yaml(pdir / "config.yaml", config)
    _write_common(pdir)
    (pdir / "skills").mkdir(exist_ok=True)
    (pdir / "skill-bundles").mkdir(exist_ok=True)
    _render_route_scripts(pdir)
    _write_distribution(pdir, name, "Composed Hermes multiplexer (DEFAULT) profile")


def _inject_self_plugin(config: dict[str, Any], orchestrator_profile: str) -> None:
    """Enable this plugin on a rendered coworker config and record which profile
    is the orchestrator, so its onboard tools load fleet-wide and check_fn can
    gate them. Append-if-absent preserves the fixture's list order."""
    plugins = config.setdefault("plugins", {})
    enabled = plugins.setdefault("enabled", [])
    if _SELF_PLUGIN not in enabled:
        enabled.append(_SELF_PLUGIN)
    settings = plugins.setdefault("entries", {}).setdefault(_SELF_PLUGIN, {}).setdefault("settings", {})
    settings["orchestrator_profile"] = orchestrator_profile


_REDRIVE_PLUGIN = "nv-delivery-redrive"


def _inject_redrive_plugin(config: dict[str, Any], orchestrator_profile: str) -> None:
    """Enable nv-delivery-redrive on a rendered profile, so a busy Bot Mode delivery is
    re-driven fleet-wide (FLEET-F62.h); it tracks nothing without ``orchestrator_profile``."""
    plugins = config.setdefault("plugins", {})
    enabled = plugins.setdefault("enabled", [])
    if _REDRIVE_PLUGIN not in enabled:
        enabled.append(_REDRIVE_PLUGIN)
    settings = plugins.setdefault("entries", {}).setdefault(_REDRIVE_PLUGIN, {}).setdefault("settings", {})
    settings["orchestrator_profile"] = orchestrator_profile


_FIRECRAWL_DISABLE = ("web-firecrawl", "browser-firecrawl")


def _disable_firecrawl_providers(config: dict[str, Any]) -> None:
    # `plugins.disabled` matches a bundled backend by manifest name and wins ahead of the
    # bundled-backend auto-load, so disabling the firecrawl providers stops the multiplex
    # boot warm-up from reading their unscoped FIRECRAWL_API_KEY (§D8). Append-if-absent
    # preserves any operator-set disable and keeps a re-render idempotent.
    disabled = config.setdefault("plugins", {}).setdefault("disabled", [])
    for name in _FIRECRAWL_DISABLE:
        if name not in disabled:
            disabled.append(name)


def _merged_spine_config(spines: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for spine in spines.values():
        merged = _deep_merge(merged, spine.get("config") or {})
    return merged


# --- GOV-F27: per-role MCP allow-list / server registry --------------------
# A role declares its MCP servers under ``types.<role>.mcp`` (a structured block,
# not a scalar trait). The render emits, per profile, a scoped ``mcp_servers``
# block (only that role's servers) with a fail-safe ``trust``/utility policy, a
# validated UNION on the DEFAULT/launch profile (the process-global multiplex
# registry the shared gateway discovers once at startup), and — into EVERY
# profile — the full profile-keyed ``mcp_scope`` the single nv-fleet-gates
# pre_tool_call predicate enforces at call time.

# ``${...}`` refs core resolves WITHOUT an env read (tools/mcp_tool.py:710-728
# _context_var_value). Exempt from the env-ref refusal because they never trigger
# the unscoped-secret read that zeroes all MCP at multiplex startup.
_MCP_CONTEXT_REFS = frozenset(
    {"userHome", "workspaceFolder", "workspaceFolderBasename", "pathSeparator", "/"}
)
_MCP_ENV_REF_RE = re.compile(r"\$\{([^}]*)\}")
_MCP_GLOB_CHARS = ("*", "?", "[", "]")
# Transport strings by connection class: tools/mcp_tool.py:3656 selects SSE for a
# url server; a url server otherwise speaks Streamable HTTP; a command server is
# stdio. Only a declared transport whose class CONTRADICTS the connection is a
# render error — an unknown/future value is preserved verbatim, not rejected.
_MCP_REMOTE_TRANSPORTS = frozenset(
    {"sse", "http", "https", "streamable-http", "streamable_http", "streamable", "ws", "websocket"}
)
_MCP_STDIO_TRANSPORTS = frozenset({"stdio"})
# Utility tool names core grants when resources/prompts are enabled
# (tools/mcp_tool.py:6905-6963); listed in a role's scope ONLY when that role
# grants the capability (else rendered false, closing the utility bypass).
_MCP_UTILITY_TOOLS: dict[str, tuple[str, ...]] = {
    "resources": ("list_resources", "read_resource"),
    "prompts": ("list_prompts", "get_prompt"),
}
# Declaration keys the render OWNS (translated into tools.*/trust); every other
# key is a connection field copied into the stanza verbatim (url/headers/command/
# args/env/transport/ssl_verify/…), so SSE/auth/TLS/lifecycle survive unchanged.
_MCP_MANAGED_KEYS = frozenset({"include", "resources", "prompts", "trust"})
_MCP_SCOPE_SETTINGS = "plugins.entries.nv-fleet-gates.settings"


def _mcp_sanitize(value: Any) -> str:
    # Verbatim replica of core sanitize_mcp_name_component (tools/mcp_tool.py:6841-6849)
    # so a rendered scope key equals the model-facing name the gateway registers.
    return re.sub(r"[^A-Za-z0-9_]", "_", str(value or ""))


def _mcp_prefixed(server: str, tool: str) -> str:
    return f"mcp__{_mcp_sanitize(server)}__{_mcp_sanitize(tool)}"


def _mcp_iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for sub in value.values():
            yield from _mcp_iter_strings(sub)
    elif isinstance(value, (list, tuple)):
        for sub in value:
            yield from _mcp_iter_strings(sub)


def _mcp_reject_env_refs(server: str, connection: dict[str, Any], allowed: frozenset = frozenset()) -> None:
    """Refuse non-global env refs in an MCP connection value, except the names the fleet spec lists in
    ``mcp_env_refs`` (exact names). That opt-in is only for SINGLE-PROFILE gateways (multiplex off: core's
    get_secret then reads os.environ, never an unscoped multiplex read) without OneCLI, where the
    credential reaches the gateway pod's own env from a Kubernetes Secret."""
    from agent.secret_scope import _is_global_env

    for text in _mcp_iter_strings(connection):
        for match in _MCP_ENV_REF_RE.finditer(text):
            ref = match.group(1).strip()
            if ref in _MCP_CONTEXT_REFS:
                continue
            name = ref[len("env:"):].strip() if ref.startswith("env:") else ref
            if name in allowed:
                continue
            if ref.startswith("env:"):
                var = ref[len("env:"):].strip()
                if _is_global_env(var):
                    continue
                raise CompositionError(
                    f"mcp server {server!r}: non-global env-ref '${{env:{var}}}' in a connection "
                    "value; authenticated remote MCP uses an OneCLI-proxied URL (credential injected "
                    "at egress), not a startup secret read"
                )
            if _is_global_env(ref):
                continue
            raise CompositionError(
                f"mcp server {server!r}: non-global env-ref '${{{ref}}}' in a connection value; a "
                "non-global secret read raises at unscoped multiplex startup and zeroes ALL MCP"
            )


def _mcp_transport(server: str, decl: dict[str, Any]) -> str:
    """Policy transport ('remote'|'stdio'); fail-closed on an ambiguous connection."""
    def _present(key: str) -> bool:
        if key not in decl or decl[key] is None:
            return False
        value = decl[key]
        if not isinstance(value, str) or not value.strip():
            raise CompositionError(f"mcp server {server!r}: {key!r} must be a non-empty string")
        return True

    has_url = _present("url")
    has_cmd = _present("command")
    if has_url and has_cmd:
        raise CompositionError(
            f"mcp server {server!r}: both 'url' and 'command' set — exactly one transport "
            "connection (url|command) is required"
        )
    if not has_url and not has_cmd:
        raise CompositionError(
            f"mcp server {server!r}: neither 'url' nor 'command' set — exactly one transport "
            "connection (url|command) is required"
        )
    policy = "remote" if has_url else "stdio"
    declared = decl.get("transport")
    if declared is not None:
        text = str(declared).strip().lower()
        if policy == "remote" and text in _MCP_STDIO_TRANSPORTS:
            raise CompositionError(
                f"mcp server {server!r}: declared transport {declared!r} disagrees with a url "
                "connection (remote)"
            )
        if policy == "stdio" and text in _MCP_REMOTE_TRANSPORTS:
            raise CompositionError(
                f"mcp server {server!r}: declared transport {declared!r} disagrees with a command "
                "connection (stdio)"
            )
    return policy


def _mcp_validate_include(profile: str, server: str, include_raw: Any) -> list[str]:
    # Missing/non-list include is refused, never forwarded: core treats an
    # inactive include filter as "register ALL tools" (tools/mcp_tool.py:7194),
    # a fail-open the exact-set contract cannot allow. include: [] is kept (core
    # registers nothing). isinstance is checked before any membership test so an
    # unhashable YAML value raises CompositionError, not a raw TypeError.
    if not isinstance(include_raw, list):
        raise CompositionError(
            f"{profile}: mcp server {server!r} 'include' must be a list of exact tool names "
            f"(present, list-valued), got {type(include_raw).__name__}"
        )
    out: list[str] = []
    for entry in include_raw:
        if not isinstance(entry, str) or not entry.strip():
            raise CompositionError(
                f"{profile}: mcp server {server!r} include entry must be a non-empty string, got {entry!r}"
            )
        if any(ch in entry for ch in _MCP_GLOB_CHARS):
            raise CompositionError(
                f"{profile}: mcp server {server!r} include entry {entry!r} contains glob metacharacters; "
                "an exact tool name is required (the veto's exact-name map cannot represent a glob)"
            )
        out.append(entry)
    return out


def _mcp_trust(value: Any) -> str:
    # Fail-safe: only an explicit trust: full survives as "full"; anything else
    # (absent, "trusted", misspelled) becomes "untrusted". Core defaults an ABSENT
    # trust to permissive "full" (_normalize_server_trust tools/mcp_tool.py:4615),
    # so writing untrusted explicitly is the non-vacuous enforcement.
    if isinstance(value, str) and value.strip().lower() == "full":
        return "full"
    return "untrusted"


def _mcp_server_stanza(server: str, decl: dict[str, Any],
                       allowed_env_refs: frozenset = frozenset()) -> tuple[dict[str, Any], str, list[str], bool, bool]:
    transport = _mcp_transport(server, decl)
    connection = {k: v for k, v in decl.items() if k not in _MCP_MANAGED_KEYS}
    _mcp_reject_env_refs(server, connection, allowed_env_refs)
    include = _mcp_validate_include(server, server, decl.get("include"))
    resources = decl.get("resources") is True
    prompts = decl.get("prompts") is True
    trust = _mcp_trust(decl.get("trust"))
    stanza = dict(connection)
    stanza["tools"] = {"include": include, "resources": resources, "prompts": prompts}
    stanza["trust"] = trust
    return stanza, transport, include, resources, prompts


def _mcp_scope_entries(include: list[str], resources: bool, prompts: bool) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = [("native", tool) for tool in include]
    if resources:
        entries.extend(("utility", tool) for tool in _MCP_UTILITY_TOOLS["resources"])
    if prompts:
        entries.extend(("utility", tool) for tool in _MCP_UTILITY_TOOLS["prompts"])
    return entries


def _mcp_connection_identity(stanza: dict[str, Any]) -> dict[str, Any]:
    # Identity = every emitted field except the four merged policy fields. Two
    # roles declaring the same server id must agree on it, else they must use
    # distinct ids (a shared registry key cannot hold two connections).
    return {k: v for k, v in stanza.items() if k not in ("tools", "trust")}


def _mcp_merge_into_union(union: dict[str, dict[str, Any]], server: str, stanza: dict[str, Any]) -> None:
    identity = _mcp_connection_identity(stanza)
    if server not in union:
        union[server] = copy.deepcopy(stanza)
        return
    if _mcp_connection_identity(union[server]) != identity:
        raise CompositionError(
            f"mcp server {server!r}: divergent connection identity across roles (same server id, "
            "different connection) — use distinct server ids or align the connection"
        )
    merged = union[server]["tools"]
    for tool in stanza["tools"]["include"]:
        if tool not in merged["include"]:
            merged["include"].append(tool)
    merged["resources"] = merged["resources"] or stanza["tools"]["resources"]
    merged["prompts"] = merged["prompts"] or stanza["tools"]["prompts"]
    # trust: full only if EVERY declaration is full (any non-full → untrusted).
    if stanza["trust"] != "full":
        union[server]["trust"] = "untrusted"


def _mcp_write_scope(config: dict[str, Any], full_scope: dict[str, dict[str, str]]) -> None:
    # Deep-navigate to the fleet-gates settings and REPLACE only mcp_scope (a
    # stale/inherited map is overwritten, never merged into — a leftover entry
    # would silently widen the boundary), preserving sibling settings.
    settings = config
    for part in _MCP_SCOPE_SETTINGS.split("."):
        settings = settings.setdefault(part, {})
        if not isinstance(settings, dict):
            raise CompositionError(
                f"cannot render mcp_scope: {_MCP_SCOPE_SETTINGS} is not a mapping in this profile"
            )
    settings["mcp_scope"] = copy.deepcopy(full_scope)


def _mcp_allowed_env_refs(data: dict[str, Any]) -> frozenset:
    """The fleet spec's ``mcp_env_refs``: exact env-var names an MCP connection value may reference."""
    refs = data.get("mcp_env_refs") or []
    if not isinstance(refs, list) or not all(isinstance(r, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", r) for r in refs):
        raise CompositionError("mcp_env_refs must be a list of exact upper-case env-var names")
    return frozenset(refs)


def _render_mcp_scope(
    resolved_by_type: dict[str, dict[str, Any]],
    default_config: dict[str, Any],
    default_profile: str,
    allowed_env_refs: frozenset = frozenset(),
) -> None:
    """Emit per-role mcp_servers + the DEFAULT union + the profile-keyed mcp_scope."""
    # Strip any inherited/pre-existing mcp_servers so a no-MCP profile carries
    # ONLY its role's servers (atomic replace, matching mcp_scope below).
    default_config.pop("mcp_servers", None)
    for resolved in resolved_by_type.values():
        resolved["config"].pop("mcp_servers", None)

    role_servers: dict[str, dict[str, Any]] = {}
    role_scope: dict[str, dict[str, str]] = {}
    union: dict[str, dict[str, Any]] = {}
    sanitized_servers: dict[str, str] = {}
    # Fleet-wide map from the full model-facing name to its (server, kind, tool)
    # owner. The mcp__{server}__{tool} delimiter is ambiguous when a component
    # contains "__" ((a, b__c) and (a__b, c) both yield mcp__a__b__c), and a
    # native tool can clash with a generated resource/prompt utility; either
    # would let one profile's scope key match another's registered tool, so a
    # divergent owner for the same key is refused fleet-wide.
    scope_owners: dict[str, tuple[str, str, str]] = {}

    for profile, resolved in resolved_by_type.items():
        mcp = resolved.get("mcp")
        servers_out: dict[str, Any] = {}
        scope_out: dict[str, str] = {}
        if mcp is not None:
            if not isinstance(mcp, dict):
                raise CompositionError(f"{profile}: 'mcp' must be a mapping of server-id -> stanza")
            for server, decl in mcp.items():
                if not isinstance(server, str) or not server.strip():
                    raise CompositionError(
                        f"{profile}: mcp server id must be a non-empty string, got {server!r}"
                    )
                if not isinstance(decl, dict):
                    raise CompositionError(
                        f"{profile}: mcp server {server!r} declaration must be a mapping"
                    )
                sanitized = _mcp_sanitize(server)
                prior = sanitized_servers.get(sanitized)
                if prior is not None and prior != server:
                    raise CompositionError(
                        f"mcp server sanitized-name collision: {prior!r} and {server!r} both sanitize "
                        f"to {sanitized!r}"
                    )
                sanitized_servers[sanitized] = server
                stanza, transport, include, resources, prompts = _mcp_server_stanza(server, decl, allowed_env_refs)
                servers_out[server] = stanza
                for kind, tool in _mcp_scope_entries(include, resources, prompts):
                    key = _mcp_prefixed(server, tool)
                    owner = (server, kind, tool)
                    prior = scope_owners.get(key)
                    if prior is not None and prior != owner:
                        raise CompositionError(
                            f"mcp model-name collision: {key!r} maps to both {prior!r} and {owner!r} "
                            "(the mcp__server__tool delimiter is ambiguous across these declarations)"
                        )
                    scope_owners[key] = owner
                    if key in scope_out:
                        raise CompositionError(
                            f"mcp sanitized-name collision: {key!r} produced twice in profile {profile!r}"
                        )
                    scope_out[key] = transport
                _mcp_merge_into_union(union, server, stanza)
        role_servers[profile] = servers_out
        role_scope[profile] = scope_out

    # The full profile-keyed map, written into EVERY profile (ctx.get_config
    # resolves against the active profile home, so each profile must carry the
    # whole map; the predicate selects mcp_scope[_current_profile()]). The
    # DEFAULT/multiplexer profile is the registrar, not a caller → empty scope.
    full_scope: dict[str, dict[str, str]] = {p: role_scope.get(p, {}) for p in resolved_by_type}
    full_scope[default_profile] = {}

    for profile, resolved in resolved_by_type.items():
        cfg = resolved["config"]
        if role_servers.get(profile):
            cfg["mcp_servers"] = role_servers[profile]
        _mcp_write_scope(cfg, full_scope)
    if union:
        default_config["mcp_servers"] = union
    _mcp_write_scope(default_config, full_scope)


# health: allow CC FUNC_LINES -- Phase A resolves and validates every profile before Phase B writes any, so a late refusal leaves no partial fleet; the phases share one resolved state
def compose(spec: str, out: str) -> dict[str, str]:
    """Render each coworker type + the DEFAULT profile into ``out``.

    Returns ``{profile_name: rendered_dir}`` for every profile (the DEFAULT
    multiplexer plus one per coworker type in the spec).
    """
    spec_path = Path(spec)
    spec_dir = spec_path.parent
    data = load_spec(spec)

    # Resolve the sandbox substrate BEFORE any output dir / spine read, so an unknown
    # value fails closed naming the value with no partial fleet on disk. The
    # remote-ssh substrate's scope + container-field checks fail closed here too.
    descriptor = _resolve_substrate(data)
    _validate_sandbox_scope(data, descriptor)
    _reject_openshell_container_fields(data, descriptor)
    is_remote = descriptor.kind == "remote_ssh"

    out_root = Path(out)
    out_root.mkdir(parents=True, exist_ok=True)

    skills_root = _safe_join(spec_dir, str(data.get("skills_root", "skills")))
    workflows_root = _safe_join(spec_dir, str(data.get("workflows_root", "workflows")))
    overlays_root = _safe_join(spec_dir, str(data.get("overlays_root", "overlays")))

    spines: dict[str, Any] = {}
    for sname, sinfo in (data.get("spines") or {}).items():
        source = (sinfo or {}).get("source")
        if not source:
            raise CompositionError(f"spine {sname!r} has no source")
        src = _safe_join(spec_dir, str(source))
        spines[sname] = yaml.safe_load(src.read_text(encoding="utf-8-sig")) or {}

    orchestrator_profile = _safe_name("profile", data.get("orchestrator_profile", "orchestrator"))
    default_profile = _safe_name("profile", data.get("default_profile", "default"))
    types = data.get("types") or {}

    _require_canonical_profile_names(types, default_profile, orchestrator_profile)
    roster = list(types)
    served: set[str] = {"default", *roster}
    # ING-F66: validated before any profile is written, so a bad block leaves no fleet on disk.
    ingress_params = _validate_ingress(data)

    # Phase A: resolve every coworker type and the DEFAULT config, then resolve
    # the single fleet-wide session mode ONCE — before rendering any profile.
    resolved_by_type: dict[str, dict[str, Any]] = {}
    index_required = _workflow_index_required(data)
    _check_spine_indexes(spines)
    for tname, tinfo in types.items():
        tname = _safe_name("type", tname)
        resolved_by_type[tname] = _resolve_type(tname, tinfo or {}, spines)
        resolved_by_type[tname]["workflow_index"] = _resolve_workflow_index(
            tname, resolved_by_type[tname], index_required)
        _validate_role_sources(tname, resolved_by_type[tname], skills_root, workflows_root, overlays_root)
        if resolved_by_type[tname]["workflow_index"] is not None:
            _check_soul_preview(tname, resolved_by_type[tname],
                                _fleet_messaging_section(tname, data, orchestrator_profile))
    default_config = _deep_merge(_merged_spine_config(spines), data.get("default_config") or {})
    # Optional max-age retention (fleet spec `retention:`), validated before any profile is written.
    retention_policy = _resolve_retention_policy(data)
    # Optional internal-only data boundary (fleet spec `internal_only:`), validated before any profile is written.
    internal_only_policy = _resolve_internal_only_policy(data)

    # ISO-F15 session-driver seam, enforced as an all-or-nothing pre-pass: force
    # terminal.backend to the substrate's backend (descriptor.backend — `docker` for
    # the container substrate, `ssh` for openshell) on EVERY rendered profile (every
    # coworker type AND the DEFAULT multiplexer) and reject any other backend. For the
    # container substrate the shared-container-key is also forced to ""; the remote-ssh
    # substrate has no local container, so it writes no shared key and refuses any
    # terminal.docker_* key. Validated + normalised here, before the Phase-B write loop,
    # so a violation on a later-resolved profile (DEFAULT is resolved and written last)
    # raises before out_root holds any config.yaml — no partial fleet on disk.
    for driver_tname, driver_resolved in resolved_by_type.items():
        _reject_malformed_terminal(driver_resolved["config"], driver_tname)
        _enforce_session_driver(driver_resolved["config"], driver_tname, descriptor)
    _enforce_session_driver(default_config, default_profile, descriptor)

    # ISO-F14 egress lockdown, all-or-nothing: validate the egress block once, then
    # assert EVERY profile is egress-safe here — before Phase B writes anything — so
    # a collision on a late-resolved profile (DEFAULT is asserted last) raises with
    # no partial fleet on disk. _enforce_egress does the writing per profile in the
    # Phase-B loop below. An absent egress block leaves enforcement off, so dev/test
    # specs render unchanged.
    egress_block = data.get("egress")
    # OSH-F64 §D7.1: validate a present egress.onecli_secret_ids on EITHER substrate — the
    # container path never reaches _validate_openshell_egress, so without this a container
    # spec could silently ship an empty grant list and revoke identities at onboard.
    if isinstance(egress_block, dict) and "onecli_secret_ids" in egress_block:
        _validate_openshell_secret_ids(egress_block["onecli_secret_ids"])
    if is_remote:
        # OSH-F63: the remote-ssh substrate's egress is a per-profile `openshell
        # policy` file (not the container docker_* env), so an openshell fleet must
        # declare its egress; the container egress pipeline stays off (egress_params
        # None). fleet_name/keys_dir feed the per-profile ssh block + provision plan.
        if egress_block is None:
            raise CompositionError(
                "substrate 'openshell' requires an egress block (the per-profile "
                "openshell policy allow-set: proxy_addr, inference_route)")
        openshell_params = _validate_openshell_egress(egress_block)
        _refuse_gateway_type_collision(resolved_by_type, openshell_params["inference_provider"],
                                       _safe_name("project", data.get("project", "fleet")))
        # An `openshell_api: "0.1"` fleet targets the OpenShell 0.1.2 Kubernetes driver.
        osh_v01 = openshell_params.get("openshell_api") == _OPENSHELL_API_V01
        ssh_workspace = openshell_params.get("workspace") if osh_v01 else None
        unknown_anon = sorted(set(openshell_params["anonymous_reads"]) - set(resolved_by_type))
        if unknown_anon:
            raise CompositionError(
                f"egress.anonymous_reads names {unknown_anon}, which are not declared coworker types")
        mirror_roles = (openshell_params.get("package_mirror") or {}).get("roles") or []
        unknown_mirror = sorted(set(mirror_roles) - set(resolved_by_type))
        if unknown_mirror:
            raise CompositionError(
                f"egress.package_mirror.roles names {unknown_mirror}, which are not declared coworker types")
        provider_catalog = _validate_provider_catalog(data)
        if not osh_v01:
            with_gitconfig = sorted(n for n, p in provider_catalog.items() if "gitconfig" in p)
            if with_gitconfig:
                raise CompositionError(
                    f"providers {with_gitconfig}: gitconfig needs openshell_api \"0.1\" (provider "
                    f"profile placeholders); the 0.0.72 lane renders gitconfig-github only")
        # Resolve every type's provider opt-ins up front, so an unknown provider named by
        # any type fails closed HERE — before the Phase-B loop writes a distribution (the
        # same all-or-nothing discipline as the egress/ssh-key pre-passes).
        providers_by_type = {
            name: _type_providers(data, name, provider_catalog)
            for name in resolved_by_type
        }
        _refuse_worker_credential_provider(providers_by_type,
                                           openshell_params.get("inference_provider"))
        # AC-OSH-F64.b-1 / §D1: under the single-authority posture a FLEET-F62.c type-opted
        # provider must not re-add the dropped OneCLI 18255 hop or the inference route to a worker
        # policy (inference is gateway-only; the base host-guard forbids neither). Fail closed here
        # — before any distribution is written — if any opted-in provider endpoint resolves to one.
        if openshell_params.get("inference_provider") is not None:
            def _canon_hp(addr: str) -> tuple[str, int]:
                # Canonicalize the host (case, trailing dot, docker-bridge alias) so a type-opted
                # FQDN or alias variant cannot slip the inference route or the 18255 hop past this
                # guard.
                h, p = _openshell_hostport(addr)
                return _canon_host(h), p
            inf_hp = _canon_hp(openshell_params["inference_route"])
            onecli_hp = (_OSH_F64B_ONECLI_HOP[0].casefold(), _OSH_F64B_ONECLI_HOP[1])
            for tname, provs in providers_by_type.items():
                for pname, pspec in provs:
                    for ep in pspec.get("endpoints") or []:
                        if osh_v01:
                            _assert_v01_host_allowed(ep, f"{tname}: provider {pname!r} endpoint")
                        ep_hp = _canon_hp(ep)
                        if ep_hp == onecli_hp:
                            raise CompositionError(
                                f"{tname}: provider {pname!r} endpoint {ep!r} is the superseded "
                                f"OneCLI 18255 hop, dropped under the OSH-F64.b single-authority "
                                f"posture")
                        if ep_hp == inf_hp:
                            raise CompositionError(
                                f"{tname}: provider {pname!r} endpoint {ep!r} is the inference "
                                f"route — inference is a gateway-only endpoint, never a worker one")
        if osh_v01:
            _finalize_provider_gitconfigs(provider_catalog)
        egress_params = None
        fleet_name = _safe_name("project", data.get("project", "fleet"))
        keys_dir = _openshell_keys_dir()
    else:
        if isinstance(egress_block, dict) and _trust.SOURCE_NAME in egress_block:
            raise CompositionError(
                f"{_trust.SPEC_KEY} is openshell-only (the live OpenShell bundle has no consumer "
                f"on substrate {descriptor.substrate!r})")
        osh_v01 = False
        ssh_workspace = None
        egress_params = _validate_egress_spec(egress_block) if egress_block is not None else None
        openshell_params = None
        providers_by_type = {}
        fleet_name = None
        keys_dir = None
    # OSH-F64.b single-authority posture is spec-gated on egress.inference_provider (ADR §D4):
    # non-None only on openshell + when the spec declares it. Absent → the legacy §D7 render.
    osh_f64b_provider = openshell_params.get("inference_provider") if openshell_params else None
    openshell_trust = openshell_params.get("openshell_trust") if openshell_params else None

    # FLEET-F62.e: NO_PROXY and trust-input refusals on the resolved configs, before Phase B
    # writes anything, so a refusal leaves no partial fleet.
    if is_remote:
        prepass = [*resolved_by_type.items(), (default_profile, {"config": default_config})]
        for pname, presolved in prepass:
            _forbid_bridge_no_proxy(presolved["config"], pname)
            if openshell_trust is not None:
                _validate_openshell_trust_profile(presolved["config"], pname)

    # Safety pins: a declared subagent cap the managed one would raise is refused here,
    # before Phase B writes anything.
    for pname, pconfig in [*((t, r["config"]) for t, r in resolved_by_type.items()),
                           (default_profile, default_config)]:
        _refuse_raised_delegation_cap(pconfig, pname)

    # Shared-learnings clone (MEM-F43) — enforced per coworker type below, never on
    # the DEFAULT/multiplexer gateway root. Mount composition (ISO-F13) owns each
    # coworker's docker_volumes. Both are resolved here, before the egress pre-pass,
    # so the pre-pass can project them onto a copy of every coworker; the Phase-B
    # write loop reuses the same values.
    shared_learnings_root = data.get("shared_learnings_root")
    workspace_root = data.get("workspace_root")
    install_surfaces = data.get("install_surfaces")

    if egress_params is not None:
        for eg_tname, eg_resolved in resolved_by_type.items():
            # A coworker's docker_volumes is composed by ISO-F13's _enforce_mount_composition
            # (plus the shared-learnings clone) in the write loop, so a spec-declared or a
            # composition-generated CA-target mount only surfaces there. Project both onto a
            # deep copy and assert against THAT, so such a mount is rejected before any profile
            # is written; the copy leaves the resolved config untouched for the write loop,
            # which composes it again.
            projected = copy.deepcopy(eg_resolved["config"])
            if shared_learnings_root:
                _enforce_shared_learnings(
                    projected, str(shared_learnings_root),
                    is_orchestrator=(eg_tname == orchestrator_profile),
                )
            _enforce_mount_composition(
                projected, eg_tname, workspace_root, install_surfaces,
                shared_learnings_root, is_orchestrator=(eg_tname == orchestrator_profile),
                descriptor=descriptor,
            )
            _assert_egress_safe(projected, egress_params, eg_tname, descriptor)
        # DEFAULT never goes through mount composition, so its raw config IS what is written.
        _assert_egress_safe(default_config, egress_params, default_profile, descriptor)

    session_flags = _resolve_session_mode(default_config, resolved_by_type)
    # Per-role MCP scope needs the whole fleet's declarations (per-role subsets,
    # the DEFAULT union, and the profile-keyed veto policy in every profile), so
    # it runs ONCE here — after Phase A resolve, before the per-profile writes.
    _render_mcp_scope(resolved_by_type, default_config, default_profile, _mcp_allowed_env_refs(data))

    # OSH-F63: create every per-profile ssh_key placeholder up front (all-or-nothing,
    # fail-closed) BEFORE the Phase-B loop writes any distribution — a collision on a
    # late profile must never leave an earlier profile's config on disk.
    if is_remote:
        _prepare_openshell_ssh_keys(keys_dir, list(resolved_by_type))

    # Phase B: render each profile, applying the fleet session mode after
    # retention and before the canonical-layout / port / route checks.
    rendered: dict[str, str] = {}
    for tname, resolved in resolved_by_type.items():
        _inject_self_plugin(resolved["config"], orchestrator_profile)
        _inject_redrive_plugin(resolved["config"], orchestrator_profile)
        if ingress_params is not None:
            # ctx.get_config reads the ACTIVE profile's settings, so the remap gate in a
            # coworker's own process needs the orchestrator's name rendered there too.
            _set_dotted(resolved["config"], f"plugins.entries.{_INGRESS_PLUGIN}.settings.orchestrator_profile",
                        orchestrator_profile)
        _enforce_retention(resolved["config"], retention_policy)
        # The shared-learnings clone and mount composition are container-substrate
        # writers of terminal.docker_volumes; the remote-ssh substrate has no local
        # container to bind into (container-mount fields are refused up front), so
        # both are skipped for it — no docker_* key is emitted for openshell.
        if shared_learnings_root and not is_remote:
            _enforce_shared_learnings(
                resolved["config"], str(shared_learnings_root),
                is_orchestrator=(tname == orchestrator_profile),
            )
        # The single, final owner of terminal.docker_volumes — runs after
        # _enforce_shared_learnings (the only earlier writer) so it composes the closed
        # policed set on top of the permitted clone mount.
        if not is_remote:
            _enforce_mount_composition(
                resolved["config"], tname, workspace_root, install_surfaces,
                shared_learnings_root, is_orchestrator=(tname == orchestrator_profile),
                descriptor=descriptor,
            )
        _enforce_memory_policy(resolved["config"])
        _enforce_curator(resolved["config"])
        _validate_approval_lists(resolved["config"], include_allowlist=True)
        _strip_fleet_uniform_approvals(resolved["config"])
        _enforce_deny_floor(resolved["config"])
        _render_engage(resolved["config"])
        _apply_session_mode(resolved["config"], session_flags, is_default=False)
        _require_canonical_platform_layout(resolved["config"])
        _forbid_coworker_port_binding(resolved["config"], tname)
        _forbid_coworker_webhook_routes(resolved["config"], tname)
        if egress_params is not None:
            _enforce_egress(resolved["config"], egress_params, tname, descriptor)
        # OSH-F63: the builtin-ssh terminal block must be written BEFORE the config
        # is serialized; the per-profile openshell policy is a separate file written
        # AFTER (so _render_coworker does not need to know about it).
        if is_remote:
            _enforce_openshell_ssh(resolved["config"], tname, fleet_name, keys_dir, ssh_workspace)
            if osh_f64b_provider is not None:
                _enforce_openshell_inference_provider(
                    resolved["config"], tname, osh_f64b_provider,
                    model_id=(resolved["model"] or {}).get("default"))
            elif openshell_params["pinned_offline_lane"]:
                _enforce_openshell_chain_dial(resolved["config"], tname,
                                              openshell_params["chain_addr"],
                                              None if openshell_trust else openshell_params["ca_bundle"])
            if osh_v01:
                # 5f: no TCP listener in a 0.1 worker workload (legacy seccomp mode).
                _enforce_openshell_v01_worker_guards(resolved["config"], tname)
                # 5g (ssh topology): OpenShell injects provider placeholders into the worker's
                # ssh/exec sessions itself; no credential name is ever passed through here.
                # Every catalog provider's names, not just this role's: a role that did not opt in
                # must not export another provider's real gateway-pod value either.
                _assert_openshell_v01_no_credential_passthrough(
                    resolved["config"], tname, sorted(provider_catalog.items()),
                    _v01_inference_envs(osh_f64b_provider))
            if openshell_params["pinned_offline_lane"]:
                _disable_firecrawl_providers(resolved["config"])
            if openshell_trust is not None:
                _enforce_openshell_trust(resolved["config"], openshell_trust)
        _enforce_internal_only(resolved["config"], internal_only_policy, tname)
        pdir = out_root / tname
        _render_coworker(pdir, tname, resolved, skills_root, workflows_root, overlays_root,
                         _fleet_messaging_section(tname, data, orchestrator_profile))
        if is_remote:
            # The GitHub credential-helper gitconfig is a FLEET-F62.c (github.com) artifact; on a 0.1
            # fleet the per-provider gitconfig includes below take its place.
            if providers_by_type.get(tname) and not osh_v01:
                _render_openshell_gitconfig(pdir)
            if osh_v01:
                # git smart-HTTP credential includes for opted-in providers
                # (skills/nv-gitconfig/gitconfig-<name>, placeholder only).
                _render_provider_gitconfigs(pdir, providers_by_type.get(tname))
                # 0.1: the worker policy carries no lane hop, no inference endpoint and no
                # catalog-provider endpoint. Inference and provider egress come from the attached
                # provider profiles (`--provider`, composed as _provider_<name>). Only anonymous
                # reads stay user-authored.
                _enforce_openshell_policy(pdir, tname, [], None,
                                          openshell_params["filesystem_read_only"],
                                          openshell_params["binaries"], [],
                                          extra_read_only=[
                                              p for p in _OSH_V01_WORKER_FS_READ_ONLY
                                              if p not in (openshell_params["filesystem_read_only"]
                                                           or [])],
                                          # spec lanes first, then the device floor.
                                          extra_read_write=[
                                              *(openshell_params["filesystem_read_write"] or []),
                                              *(p for p in _OSH_V01_WORKER_FS_READ_WRITE
                                                if p not in (openshell_params["filesystem_read_write"]
                                                             or []))],
                                          anonymous_reads=openshell_params["anonymous_reads"].get(tname),
                                          package_mirror=_v01_package_mirror_for(
                                              openshell_params.get("package_mirror"), tname))
            elif osh_f64b_provider is not None:
                # OSH-F64.b worker policy = D1 minus inference (workers issue no model call):
                # the broker 18777 raw hop ONLY; the 18255 proxy hop is dropped from the allow-set.
                # Opted-in FLEET-F62.c provider endpoints still apply to the worker.
                _enforce_openshell_policy(pdir, tname, [openshell_params["broker_addr"]],
                                          providers_by_type.get(tname),
                                          openshell_params["filesystem_read_only"],
                                          openshell_params["binaries"],
                                          [openshell_params["broker_addr"]],
                                          extra_read_write=openshell_params["filesystem_read_write"],
                                          anonymous_reads=openshell_params["anonymous_reads"].get(tname))
            else:
                _enforce_openshell_policy(pdir, tname, openshell_params["allow"],
                                          providers_by_type.get(tname),
                                          openshell_params["filesystem_read_only"],
                                          openshell_params["binaries"],
                                          openshell_params["raw_hops"],
                                          extra_read_write=openshell_params["filesystem_read_write"],
                                          anonymous_reads=openshell_params["anonymous_reads"].get(tname))
        rendered[tname] = str(pdir)

    _enforce_retention(default_config, retention_policy)
    _enforce_memory_policy(default_config)
    _enforce_curator(default_config)
    _validate_approval_lists(default_config, include_allowlist=False)
    _strip_fleet_uniform_approvals(default_config)
    _force_default_allowlist_empty(default_config)
    _strip_default_timezone(default_config)
    _enforce_deny_floor(default_config)
    _render_engage(default_config)
    _apply_session_mode(default_config, session_flags, is_default=True)
    _enforce_multiplex(default_config)
    _enforce_watchdog_floor(default_config)
    _require_canonical_platform_layout(default_config)
    if ingress_params is not None:
        _render_ingress(default_config, ingress_params, orchestrator_profile)
    _validate_webhook_routes(default_config, served,
                             ingress_route=ingress_params["route"] if ingress_params else None)
    if egress_params is not None:
        _enforce_egress(default_config, egress_params, default_profile, descriptor)
    # The §D7.1 OneCLI grant map is legacy-only: OneCLI is inert under single authority.
    if (is_remote and osh_f64b_provider is None
            and openshell_params.get("onecli_secret_ids") is not None):
        _enforce_openshell_secret_sets(default_config, roster, openshell_params["onecli_secret_ids"])
    if is_remote and osh_f64b_provider is not None:
        # OSH-F64.b: the gateway/default profile runs the served model turns in its profile-scoped
        # children, so under single-authority inference it ALSO reaches inference — render its
        # provider config so the placeholder + per-profile headers are present on the gateway too.
        _enforce_openshell_inference_provider(default_config, default_profile, osh_f64b_provider)
    if osh_v01:
        _assert_openshell_v01_no_credential_passthrough(
            default_config, default_profile, sorted(provider_catalog.items()),
            _v01_inference_envs(osh_f64b_provider))
    if is_remote and openshell_params["pinned_offline_lane"]:
        _disable_firecrawl_providers(default_config)
    if openshell_trust is not None:
        _enforce_openshell_trust(default_config, openshell_trust)
    _enforce_internal_only(default_config, internal_only_policy, default_profile)
    ddir = out_root / default_profile
    _inject_redrive_plugin(default_config, orchestrator_profile)
    _render_default(ddir, default_profile, default_config)
    _render_bound_route_scripts(out_root, default_config, default_profile)
    if ingress_params is not None:
        _render_ingress_script(ddir)
        _ingress_module().render_host(ingress_params, out_root)
    # OSH-F64.b (D2): render the gateway APF policy for the model-call sandbox (the default
    # profile) — the inference REST provider endpoint (exactly 4 method+paths, no on-endpoint
    # credential field) + the broker 18777 raw hop; the 18255 proxy hop is dropped. The legacy
    # §D7 render leaves the default profile unsandboxed (back-compat).
    # 0.1: no gateway policy. The gateway (default profile, hermes serve) runs in a
    # plain gateway Deployment, never in an OpenShell workload: legacy seccomp mode breaks
    # TCP listeners there (5f).
    if is_remote and osh_f64b_provider is not None and not osh_v01:
        # The gateway sandbox issues the model-call Python HTTP request, so its executable
        # allow-list MUST permit the venv interpreter (§D2) whether or not egress.binaries listed
        # it — else the policy-allowed REST endpoint is unreachable by the actual process.
        gateway_binaries = list(openshell_params["binaries"] or [])
        for binary in (_OSH_F64B_MODEL_CALL_BINARY, _OSH_F64B_MODEL_CALL_BINARY_V0225,
                       _OSH_F64B_MODEL_CALL_STORE_PYTHON):
            if binary not in gateway_binaries:
                gateway_binaries.append(binary)
        _enforce_openshell_policy(
            ddir, "gateway",
            [openshell_params["inference_route"], openshell_params["broker_addr"]],
            filesystem_read_only=openshell_params["filesystem_read_only"],
            binaries=gateway_binaries,
            raw_hops=[openshell_params["broker_addr"]],
            rest_overrides={
                openshell_params["inference_route"]: {
                    "rules": _OSH_F64B_INFERENCE_RULES,
                }
            },
            # GATEWAY-ONLY (§D2 / AC-2 reachability): the model-call sandbox runs Hermes, so it
            # needs the runtime paths the worker minimal set omits. Workers never get these.
            extra_read_only=list(_OSH_F64B_GATEWAY_FS_READ_ONLY),
            extra_read_write=list(_OSH_F64B_GATEWAY_FS_READ_WRITE),
        )
    rendered[default_profile] = str(ddir)

    # Emit the machine-wide managed-scope fragment after every profile validated
    # and rendered. It is NOT added to `rendered`: the mapping is profile-name ->
    # distribution dir, and the fragment is a machine-wide config file, not a
    # profile (onboarding installs only the coworker TYPE profiles).
    managed_dir = out_root / _MANAGED_FRAGMENT_DIR
    managed_dir.mkdir(parents=True, exist_ok=True)
    # FLEET-F62: the security-critical fleet role map lives at the operator-owned
    # managed scope (nv-fleet-gates reads it there), so a worker cannot rewrite its
    # own role via per-profile config.
    profile_roles_map = {
        tname: ("orchestrator" if tname == orchestrator_profile else "worker")
        for tname in roster
    }
    # Derive the managed authorization map from the same helper used for
    # terminal.ssh_host (the ssh-config alias) so the two values cannot drift — the
    # veto compares TERMINAL_SSH_HOST (== the rendered ssh_host) to this managed value.
    expected_ssh_host_map = (
        {tname: _openshell_ssh_alias(fleet_name, tname, ssh_workspace) for tname in roster}
        if is_remote else None
    )
    managed_fragment = _build_managed_fragment(
        profile_roles_map, expected_ssh_host_map,
        disable_install_scan=bool(is_remote and openshell_params["pinned_offline_lane"]))
    if egress_params is not None:
        # ISO-F14: the managed-scope layer deep-merges managed-wins onto every
        # profile at load, so proxy.enabled:false here forces the egress topology
        # un-overridably even if a per-profile value later diverged.
        _set_dotted(managed_fragment, "proxy.enabled", False)
    _write_yaml(managed_dir / "config.yaml", managed_fragment)

    return rendered
