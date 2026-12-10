#!/usr/bin/env python3
"""Fork-line ty gate: HEAD's blocking ty errors against two baselines, pure upstream and the previous fork line.

Fork-only CI (the "ty gate (fork line)" step of .github/workflows/lint.yml), kept beside its tests so the fork's Hermes
core stays upstream's. ty_fork_baseline.json pins exactly two baseline commits:

- ``upstream``: the pure upstream release tag this fork line is built on. The port is plugin-only, so errors that
  upstream's own code carries are excused, never fixed here.
- ``fork_line``: the previous fork line, so the fork's pre-existing errors stay grandfathered.

Each is scanned in a temporary worktree with the gate's own pinned ty, isolated analysis env and blocking policy
(scripts/ci/lint_baseline.py, scripts/lint_diff.py). A HEAD error passes only when its stable key is in the upstream
result OR in the fork-line result; every other blocking error fails.

Errors match by a stable key (rule, path, message; never the line number), counted as a multiset: a moved line keeps
its match, and a copy of a key beyond what a baseline has is not excused by it (the n-th copy passes only when one of
the baselines itself has at least n). The path is part of the key, so on a path the fork changed versus upstream the
upstream excuse covers only a key that the pure upstream scan reports on that same path.

Fail-closed (exit 2): a missing or unreadable spec, a spec without both baselines or with any other, a spec for
another ty version than the gate pins, a ty binary that is not that version, a baseline commit that cannot be read, a
ty configuration that differs between HEAD and a baseline commit, or a baseline scan whose count or key digest differs
from the spec. The spec's counts and digests are written by ``ty_fork_gate.py baseline --write``, never by hand.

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
SCHEMA = 2
BASELINES = ("upstream", "fork_line")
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
    pinned = lb.pinned_ty_version(repo)
    if spec.get("ty_version") != pinned:
        raise BaselineUnavailable(
            f"fork ty baseline spec {rel} is for ty {spec.get('ty_version')!r}; the gate pins ty {pinned}: rescan it "
            "with `ty_fork_gate.py baseline --write`"
        )
    baselines = spec.get("baselines")
    if not (isinstance(baselines, dict) and sorted(baselines) == sorted(BASELINES)):
        raise BaselineUnavailable(f"fork ty baseline spec {rel}: baselines must be exactly {', '.join(BASELINES)}")
    for name in BASELINES:
        entry = baselines[name]
        if not isinstance(entry, dict):
            raise BaselineUnavailable(f"fork ty baseline spec {rel}: baseline {name} is not an object")
        sha, ref = entry.get("sha"), entry.get("ref")
        if not (isinstance(sha, str) and _FULL_SHA.fullmatch(sha)):
            raise BaselineUnavailable(f"fork ty baseline spec {rel}: {name}.sha must be a full 40-hex commit id")
        if not (isinstance(ref, str) and ref.strip()):
            raise BaselineUnavailable(f"fork ty baseline spec {rel}: {name}.ref is empty")
        if not for_write:
            count, digest = entry.get("blocking_errors"), entry.get("key_digest")
            if not (isinstance(count, int) and not isinstance(count, bool) and count >= 0):
                raise BaselineUnavailable(f"fork ty baseline spec {rel}: {name}.blocking_errors must be a count")
            if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)):
                raise BaselineUnavailable(f"fork ty baseline spec {rel}: {name}.key_digest must be a sha256 hex digest")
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


def classify(baselines: dict[str, list[dict]], head: list[dict]) -> tuple[dict[str, int], list[dict]]:
    """``(counts, failing)``: the n-th HEAD error of a key is excused by each baseline that has at least n of that key;
    it fails when neither baseline does."""
    have = {name: Counter(key(e) for e in baselines[name]) for name in BASELINES}
    seen: Counter[tuple[str, str, str]] = Counter()
    counts = {"total": 0, "upstream_only": 0, "fork_line_only": 0, "both": 0, "failing": 0}
    failing: list[dict] = []
    for e in sorted(head, key=lambda d: (d["path"], int(d.get("line") or 0), d["rule"], d["message"])):
        k = key(e)
        n = seen[k]
        seen[k] += 1
        up, fork = n < have["upstream"][k], n < have["fork_line"][k]
        counts["total"] += 1
        if up and fork:
            counts["both"] += 1
        elif up:
            counts["upstream_only"] += 1
        elif fork:
            counts["fork_line_only"] += 1
        else:
            counts["failing"] += 1
            failing.append(e)
    return counts, failing


def _ty_cmd(repo: Path, ty_bin: str | None) -> list[str]:
    return [ty_bin] if ty_bin else lb.resolve_ty(repo)


def check_ty(spec: dict[str, object], ty_cmd: list[str]) -> None:
    found = lb._ty_version_of(ty_cmd)
    if found != spec["ty_version"]:
        raise BaselineUnavailable(f"fork ty baselines need ty {spec['ty_version']}; the gate's ty is {found or 'unknown'}")


def scan_baseline(repo: Path, name: str, entry: dict[str, object], ty_cmd: list[str], ty_python: Path) -> list[dict]:
    sha = str(entry["sha"])
    if lb._git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
        lb._git(repo, "fetch", "--no-tags", "--quiet", "origin", sha, check=False)
        if lb._git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
            raise BaselineUnavailable(f"{name} ty baseline commit {sha[:12]} ({entry['ref']}) cannot be read")
    head_cfg = ty_config_digest(repo)
    with lb._base_worktree(repo, sha) as wt:
        if ty_config_digest(wt) != head_cfg:
            raise BaselineUnavailable(
                f"the ty configuration differs between HEAD and the {name} baseline commit {sha[:12]}: the baseline "
                "must be scanned with the gate's own configuration"
            )
        return blocking(lb._run_ty(wt, None, ty_cmd, ty_python=ty_python))


def gate(repo: Path, spec_rel: str, ty_bin: str | None) -> tuple[int, str, list[dict]]:
    """``(rc, markdown, failing)``: 0 when every HEAD blocking ty error is in one of the two baselines, 1 when some is
    in neither, 2 when a baseline cannot be used."""
    try:
        spec = load_spec(repo, spec_rel)
        entries: dict[str, dict] = spec["baselines"]  # type: ignore[assignment]
        ty_cmd = _ty_cmd(repo, ty_bin)
        check_ty(spec, ty_cmd)
        scans: dict[str, list[dict]] = {}
        with lb._ty_analysis_python(None) as ty_python:
            for name in BASELINES:
                scans[name] = scan_baseline(repo, name, entries[name], ty_cmd, ty_python)
                want = entries[name]
                if len(scans[name]) != want["blocking_errors"] or key_digest(scans[name]) != want["key_digest"]:
                    raise BaselineUnavailable(
                        f"the {name} baseline scan ({len(scans[name])} blocking errors, digest "
                        f"{key_digest(scans[name])[:12]}) differs from the spec ({want['blocking_errors']}, "
                        f"{str(want['key_digest'])[:12]})"
                    )
            head = blocking(lb._run_ty(repo, None, ty_cmd, ty_python=ty_python))
    except _FAILURES as exc:
        return 2, f"## ty gate (fork line)\n\n_ty gate failed closed: {exc}_\n", []
    counts, failing = classify(scans, head)
    src = "; ".join(
        f"{name} `{entries[name]['ref']}` (`{str(entries[name]['sha'])[:12]}`) {len(scans[name])}" for name in BASELINES
    )
    out = [f"## ty gate (fork line): HEAD vs upstream OR fork line, ty {spec['ty_version']}\n",
           f"Baselines (blocking errors): {src}.\n",
           f"HEAD {counts['total']} blocking errors by stable key (rule, path, message): excused by upstream only "
           f"{counts['upstream_only']}, by the fork line only {counts['fork_line_only']}, by both {counts['both']}; "
           f"failing {counts['failing']}.\n"]
    if failing:
        out.append(f"### ❌ Blocking ty errors in neither baseline ({len(failing)})\n")
        out.extend(f"- `{e['path']}:{e.get('line') or 0}` [{e['rule']}] {e['message']}" for e in failing[:200])
        if len(failing) > 200:
            out.append(f"- … {len(failing) - 200} more")
    return (1 if failing else 0), "\n".join(out) + "\n", failing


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
        print(f"ty gate (fork line): 0 blocking type errors outside the baselines in {args.spec} (ok)")
    return rc


def cmd_baseline(args: argparse.Namespace) -> int:
    """Scan both of the spec's baseline commits; print (or ``--write``) each one's blocking-error count and key digest."""
    repo = args.repo.resolve()
    try:
        spec = load_spec(repo, args.spec, for_write=True)
        entries: dict[str, dict] = spec["baselines"]  # type: ignore[assignment]
        ty_cmd = _ty_cmd(repo, args.ty_bin)
        check_ty(spec, ty_cmd)
        with lb._ty_analysis_python(None) as ty_python:
            scans = {name: scan_baseline(repo, name, entries[name], ty_cmd, ty_python) for name in BASELINES}
    except _FAILURES as exc:
        print(f"ty fork baseline failed: {exc}", file=sys.stderr)
        return 2
    for name in BASELINES:
        entries[name]["blocking_errors"], entries[name]["key_digest"] = len(scans[name]), key_digest(scans[name])
        print(f"{name} baseline {str(entries[name]['sha'])[:12]}: {entries[name]['blocking_errors']} blocking errors, "
              f"digest {entries[name]['key_digest']}")
    if args.write:
        (repo / args.spec).write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=CODE_ROOT)
    parser.add_argument("--spec", default=SPEC)
    parser.add_argument("--ty-bin", default=None, help="ty command (default: the pinned ty, as lint_baseline finds it)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_gate = sub.add_parser("gate", help="fail when HEAD has a blocking ty error that neither baseline has")
    p_gate.add_argument("--summary", default=None, help="append the Markdown report to this file")
    p_gate.set_defaults(func=cmd_gate)
    p_base = sub.add_parser("baseline", help="scan both baseline commits; print or --write their counts and digests")
    p_base.add_argument("--write", action="store_true")
    p_base.set_defaults(func=cmd_baseline)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
