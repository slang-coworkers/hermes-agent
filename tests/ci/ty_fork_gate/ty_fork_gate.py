#!/usr/bin/env python3
"""Fork-line ty gate: HEAD's blocking ty errors against the previous fork line's.

Fork-only CI (the "ty gate (fork line)" step of .github/workflows/lint.yml), kept beside its tests so the fork's Hermes
core stays upstream's. On this fork line the blocking ty gate compares HEAD with the ty result of the previous fork
line, not with the PR base: the commit pinned in ty_fork_baseline.json, scanned in a temporary worktree with the gate's
own pinned ty, isolated analysis env and blocking policy (scripts/ci/lint_baseline.py, scripts/lint_diff.py). The
fork's pre-existing errors stay grandfathered; any blocking error that line does not have fails.

Errors match by a stable key (rule, path, message; never the line number), counted as a multiset: a moved line keeps
its match, and a second copy of a baselined error is still new.

Fail-closed (exit 2): a missing or unreadable spec, a spec for another ty version than the gate pins, a ty binary that
is not that version, a baseline commit that cannot be read, a ty configuration that differs between HEAD and that
commit, or a baseline scan whose count or key digest differs from the spec. The spec's count and digest are written by
``ty_fork_gate.py baseline --write``, never by hand.

Usage:
    ty_fork_gate.py gate [--repo DIR] [--spec FILE] [--ty-bin TY] [--summary FILE]
    ty_fork_gate.py baseline [--repo DIR] [--spec FILE] [--ty-bin TY] [--write]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from collections import Counter
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[3]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from scripts import lint_diff
from scripts.ci import lint_baseline as lb

SPEC = "tests/ci/ty_fork_gate/ty_fork_baseline.json"
SCHEMA = 1
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_FAILURES = (RuntimeError, ValueError, OSError, UnicodeDecodeError, subprocess.SubprocessError)


class BaselineUnavailable(RuntimeError):
    """The fork baseline cannot be used: the gate fails closed."""


def load_spec(repo: Path, rel: str, *, for_write: bool = False) -> dict[str, object]:
    try:
        spec = json.loads((repo / rel).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BaselineUnavailable(f"fork ty baseline spec {rel} is missing or unreadable: {exc}") from exc
    if not isinstance(spec, dict) or spec.get("schema") != SCHEMA:
        raise BaselineUnavailable(f"fork ty baseline spec {rel}: expected schema {SCHEMA}")
    sha, ref, ver = spec.get("baseline_sha"), spec.get("baseline_ref"), spec.get("ty_version")
    if not (isinstance(sha, str) and _FULL_SHA.fullmatch(sha)):
        raise BaselineUnavailable(f"fork ty baseline spec {rel}: baseline_sha must be a full 40-hex commit id")
    if not (isinstance(ref, str) and ref.strip()):
        raise BaselineUnavailable(f"fork ty baseline spec {rel}: baseline_ref is empty")
    pinned = lb.pinned_ty_version(repo)
    if ver != pinned:
        raise BaselineUnavailable(
            f"fork ty baseline spec {rel} is for ty {ver!r}; the gate pins ty {pinned}: rescan it with "
            "`ty_fork_gate.py baseline --write`"
        )
    if not for_write:
        count, digest = spec.get("blocking_errors"), spec.get("key_digest")
        if not (isinstance(count, int) and not isinstance(count, bool) and count >= 0):
            raise BaselineUnavailable(f"fork ty baseline spec {rel}: blocking_errors must be a count")
        if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)):
            raise BaselineUnavailable(f"fork ty baseline spec {rel}: key_digest must be a sha256 hex digest")
    return spec


def ty_config_digest(root: Path) -> str:
    """sha256 of the ty configuration a scan of ``root`` reads: pyproject's [tool.ty] and every tracked ty.toml."""
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8-sig"))
    tracked = [os.fsdecode(raw) for raw in lb._git_bytes(root, "ls-files", "-z").split(b"\0") if raw]
    h = hashlib.sha256(json.dumps(pyproject.get("tool", {}).get("ty"), sort_keys=True).encode("utf-8"))
    for rel in sorted(r for r in tracked if r.rsplit("/", 1)[-1] in ("ty.toml", ".ty.toml")):
        h.update(b"\0" + os.fsencode(rel) + b"\0" + (root / rel).read_bytes())
    return h.hexdigest()


def blocking(raw: str) -> list[dict]:
    """The gate's blocking ty diagnostics: lint_diff's normalisation and lint_baseline's default policy."""
    data = json.loads(raw)
    if not isinstance(data, list):
        raise BaselineUnavailable("ty report is not a list")
    ignore, prefixes = frozenset(lb.DEFAULT_TY_IGNORE_RULES), lb.DEFAULT_TY_EXCLUDE_PREFIXES
    return [e for e in lint_diff._normalize_ty(data) if lint_diff._is_blocking_ty(e, ignore, prefixes)]


def key(entry: dict) -> tuple[str, str, str]:
    return (str(entry["rule"]), str(entry["path"]), str(entry["message"]))


def key_digest(entries: list[dict]) -> str:
    rows = sorted(Counter(key(e) for e in entries).items())
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


def new_errors(baseline: list[dict], head: list[dict]) -> list[dict]:
    """Head errors with no unused baseline error of the same stable key (multiset subtraction)."""
    left = Counter(key(e) for e in baseline)
    new: list[dict] = []
    for e in sorted(head, key=lambda d: (d["path"], int(d.get("line") or 0), d["rule"], d["message"])):
        k = key(e)
        if left[k] > 0:
            left[k] -= 1
        else:
            new.append(e)
    return new


def _ty_cmd(repo: Path, ty_bin: str | None) -> list[str]:
    return [ty_bin] if ty_bin else lb.resolve_ty(repo)


def scan_baseline(repo: Path, spec: dict[str, object], ty_cmd: list[str], ty_python: Path) -> list[dict]:
    found = lb._ty_version_of(ty_cmd)
    if found != spec["ty_version"]:
        raise BaselineUnavailable(f"fork ty baseline needs ty {spec['ty_version']}; the gate's ty is {found or 'unknown'}")
    sha = str(spec["baseline_sha"])
    if lb._git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
        lb._git(repo, "fetch", "--no-tags", "--quiet", "origin", sha, check=False)
        if lb._git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
            raise BaselineUnavailable(f"fork ty baseline commit {sha[:12]} ({spec['baseline_ref']}) cannot be read")
    head_cfg = ty_config_digest(repo)
    with lb._base_worktree(repo, sha) as wt:
        if ty_config_digest(wt) != head_cfg:
            raise BaselineUnavailable(
                f"the ty configuration differs between HEAD and the fork baseline commit {sha[:12]}: the baseline "
                "must be scanned with the gate's own configuration"
            )
        return blocking(lb._run_ty(wt, None, ty_cmd, ty_python=ty_python))


def gate(repo: Path, spec_rel: str, ty_bin: str | None) -> tuple[int, str, list[dict]]:
    """``(rc, markdown, new)``: 0 when HEAD adds no blocking ty error over the fork baseline, 1 when it adds some, 2 when
    the baseline cannot be used."""
    try:
        spec = load_spec(repo, spec_rel)
        ty_cmd = _ty_cmd(repo, ty_bin)
        with lb._ty_analysis_python(None) as ty_python:
            baseline = scan_baseline(repo, spec, ty_cmd, ty_python)
            if len(baseline) != spec["blocking_errors"] or key_digest(baseline) != spec["key_digest"]:
                raise BaselineUnavailable(
                    f"the fork baseline scan ({len(baseline)} blocking errors, digest {key_digest(baseline)[:12]}) "
                    f"differs from the spec ({spec['blocking_errors']}, {str(spec['key_digest'])[:12]})"
                )
            head = blocking(lb._run_ty(repo, None, ty_cmd, ty_python=ty_python))
    except _FAILURES as exc:
        return 2, f"## ty gate (fork line)\n\n_ty gate failed closed: {exc}_\n", []
    new = new_errors(baseline, head)
    src = f"`{spec['baseline_ref']}` (`{str(spec['baseline_sha'])[:12]}`), ty {spec['ty_version']}"
    out = [f"## ty gate (fork line): HEAD vs {src}\n",
           f"Baseline {len(baseline)} blocking errors; HEAD {len(head)}; new by stable key (rule, path, message): "
           f"{len(new)}.\n"]
    if new:
        out.append(f"### ❌ New blocking ty errors ({len(new)})\n")
        out.extend(f"- `{e['path']}:{e.get('line') or 0}` [{e['rule']}] {e['message']}" for e in new[:200])
        if len(new) > 200:
            out.append(f"- … {len(new) - 200} more")
    return (1 if new else 0), "\n".join(out) + "\n", new


def cmd_gate(args: argparse.Namespace) -> int:
    rc, md, new = gate(args.repo.resolve(), args.spec, args.ty_bin)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(md)
    if rc == 1:
        lint_diff._emit_blocking_ty_errors(new)
    elif rc == 2:
        print(md.strip().splitlines()[-1].strip("_"), file=sys.stderr)
    else:
        print(f"ty gate (fork line): 0 new blocking type errors vs {args.spec} (ok)")
    return rc


def cmd_baseline(args: argparse.Namespace) -> int:
    """Scan the spec's baseline commit; print (or ``--write``) its blocking-error count and key digest."""
    repo = args.repo.resolve()
    try:
        spec = load_spec(repo, args.spec, for_write=True)
        ty_cmd = _ty_cmd(repo, args.ty_bin)
        with lb._ty_analysis_python(None) as ty_python:
            baseline = scan_baseline(repo, spec, ty_cmd, ty_python)
    except _FAILURES as exc:
        print(f"ty fork baseline failed: {exc}", file=sys.stderr)
        return 2
    spec["blocking_errors"], spec["key_digest"] = len(baseline), key_digest(baseline)
    print(f"fork baseline {str(spec['baseline_sha'])[:12]}: {spec['blocking_errors']} blocking errors, "
          f"digest {spec['key_digest']}")
    if args.write:
        (repo / args.spec).write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=CODE_ROOT)
    parser.add_argument("--spec", default=SPEC)
    parser.add_argument("--ty-bin", default=None, help="ty command (default: the pinned ty, as lint_baseline finds it)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_gate = sub.add_parser("gate", help="fail when HEAD has a blocking ty error the fork baseline does not")
    p_gate.add_argument("--summary", default=None, help="append the Markdown report to this file")
    p_gate.set_defaults(func=cmd_gate)
    p_base = sub.add_parser("baseline", help="scan the baseline commit; print or --write its count and digest")
    p_base.add_argument("--write", action="store_true")
    p_base.set_defaults(func=cmd_baseline)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
