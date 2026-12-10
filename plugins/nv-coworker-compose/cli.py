"""Argparse setup functions for nv-coworker-compose CLI verbs.

Parser-only: these build the ``hermes coworker`` and ``hermes onboard``
sub-subparser trees and nothing else. The handlers live in the package
``__init__`` and are resolved there at dispatch time, so the onboarding and
dispatch seams are looked up through the package module's globals rather than
through an alias captured in this module.
"""

from __future__ import annotations

import argparse


def setup_coworker(parser: argparse.ArgumentParser) -> None:
    """Build ``hermes coworker <subcommand>``."""
    subs = parser.add_subparsers(dest="coworker_command")
    compose_p = subs.add_parser("compose", help="Render coworker profile distributions from a coworker-types.yaml spec")
    compose_p.add_argument("spec", help="Path to coworker-types.yaml")
    compose_p.add_argument("--out", default=None, help="Output directory for the rendered distributions")
    compose_p.add_argument(
        "--provision-dry-run", action="store_true",
        help="After rendering, print the deterministic OpenShell provisioning plan "
             "(sandbox create/ssh-config/delete) for a substrate: openshell spec",
    )

    # Idempotently install the fleet under the openshell substrate into an existing
    # sandbox (compose + per-profile installs + backed-up in-place default edit + managed
    # fragment + rooms + wires + restart). Entry point openshell/install-into-sandbox.sh;
    # logic in the pure planner openshell/installer.py.
    install_osh_p = subs.add_parser(
        "install-openshell",
        help="Install the fleet under substrate: openshell into an existing sandbox",
    )
    install_osh_p.add_argument("spec", help="Path to coworker-types.yaml (substrate: openshell)")
    install_osh_p.add_argument(
        "--ref", required=True,
        help="Full 40-character commit SHA the per-plugin installs pin to",
    )
    install_osh_p.add_argument(
        "--dry-run", action="store_true",
        help="Print the ordered install plan (Phase A + Phase B) without applying it",
    )
    install_osh_p.add_argument(
        "--gateway-url", default=None,
        help="Loopback gateway /api/ws URL with a ?token or ?ticket credential; required for "
             "a real run (rooms are probed/created against the live gateway), unused with --dry-run",
    )
    install_osh_p.add_argument(
        "--policy-root", default=None,
        help="Host directory the OpenShell broker validates worker --policy paths under; when set, "
             "each worker sandbox-create --policy is rebased to <root>/render/<role>/policy-<role>.yaml "
             "(default: the gateway-internal render path)",
    )
    install_osh_p.add_argument(
        "--fork-source", default=None,
        help="Git URL or path that holds --ref when the plugin source git resolves to (a sealed fork) does "
             "not; plugin installs then clone through an installer-owned mirror under HERMES_HOME",
    )
    # Remote-gateway mode (default local: the path above, unchanged). Remote provisions worker
    # sandboxes on an in-cluster OpenShell 0.1 gateway through the broker only.
    install_osh_p.add_argument(
        "--openshell-mode", choices=["local", "remote"], default=None,
        help="local (default) or remote (in-cluster OpenShell 0.1 gateway via the broker); "
             "overrides OPENSHELL_MODE and the spec's openshell.mode",
    )
    install_osh_p.add_argument(
        "--broker-addr", default=None,
        help="remote: broker address tcp://<svc>.<ns>.svc:<port> (overrides OSH_BROKER_ADDR / spec)",
    )
    install_osh_p.add_argument(
        "--broker-token-file", default=None,
        help="remote: broker token file (overrides OSH_BROKER_TOKEN_FILE / spec)",
    )
    install_osh_p.add_argument(
        "--allow-plaintext-broker", action="store_true",
        help="remote: allow a non-cluster plaintext broker address (dev/test only)",
    )

    # For an openshell fleet that install-openshell does not install (no pinned offline lane):
    # carry the spec's egress.openshell_trust into the active gateway home, so the multiplexer
    # re-derives sandbox trust at its own start (FLEET-F62.e D4b).
    install_trust_p = subs.add_parser(
        "install-trust",
        help="Merge the spec's OpenShell trust settings into the active gateway home",
    )
    install_trust_p.add_argument("spec", help="Path to coworker-types.yaml (substrate: openshell)")


def setup_onboard(parser: argparse.ArgumentParser) -> None:
    """Build ``hermes onboard <subcommand>``."""
    subs = parser.add_subparsers(dest="onboard_command")

    project_p = subs.add_parser("project", help="Scaffold a project distribution from a repo path or URL")
    project_p.add_argument("src", help="Local path or git URL")
    project_p.add_argument("--out", default=None, help="Output directory for the scaffold")
    project_p.add_argument("--max-files", type=int, default=64, help="Bound on eligible source files scanned")

    # allow_abbrev=False: only the full --capture-requests flag opts in (no --capture, --cap prefix).
    coworker_p = subs.add_parser("coworker", help="Render + onboard coworker profiles into a gateway",
                                 allow_abbrev=False)
    coworker_p.add_argument("spec", help="Path to coworker-types.yaml")
    # Required on the standalone verb: without a gateway URL the read-only
    # preflight cannot run, so onboarding must not render/install anything.
    coworker_p.add_argument("--gateway-url", required=True, help="Loopback gateway /api/ws URL with a ?token or ?ticket credential")
    # Raw request capture (OBS-F46) is OFF by default: a dump holds conversation content.
    coworker_p.add_argument("--capture-requests", action="store_true",
                            help="Debug only: turn raw request capture (HERMES_DUMP_REQUESTS) ON in each "
                                 "installed profile's active .env for this run (default: OFF)")
