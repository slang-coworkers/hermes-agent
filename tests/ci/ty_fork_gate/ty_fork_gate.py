#!/usr/bin/env python3
"""Fork-line ty gate: HEAD's blocking ty errors against two baselines, pure upstream and the previous fork line.

Fork-only CI (the "ty gate (fork line)" step of .github/workflows/lint.yml), kept beside its tests so the fork's Hermes
core stays upstream's. ty_fork_baseline.json pins exactly two baseline commits, and this gate pins the same two SHAs
(BASELINE_SHAS), so a spec can never point a baseline anywhere else:

- ``upstream``: the pure upstream release tag this fork line is built on. The port is plugin-only, so errors that
  upstream's own code carries are excused, never fixed here.
- ``fork_line``: the previous fork line, so the fork's pre-existing errors stay grandfathered.

Each is scanned in a temporary worktree with the gate's own pinned ty, isolated analysis env and blocking policy
(scripts/ci/lint_baseline.py, scripts/lint_diff.py). A HEAD error passes only when its stable key is in the upstream
result OR in the fork-line result; every other blocking error fails.

Errors match by a stable key, never the line number: (rule, path, enclosing scope, message). The scope is the dotted
qualified name of the innermost class or function around the diagnostic's line in that tree (``<module>`` at module
level), so the same message at another site is not the baselined error, while a moved line keeps its match. Keys count
as a multiset: the n-th copy of a key passes only when one of the baselines itself has at least n. The path is part of
the key, so on a path the fork changed versus upstream the upstream excuse covers only a key that the pure upstream
scan reports on that same path and scope.

Fail-closed (exit 2): a missing or unreadable spec, a duplicate key anywhere in it, a spec without both baselines or
with any other, a baseline SHA other than the pinned one, a spec for another ty version than the gate pins, a ty
binary that is not that version (or whose ``--version`` probe fails), a baseline commit that cannot be read, a ty
configuration that differs between HEAD and a baseline commit, an untracked ty config file at a scanned root, a ty
report entry that is not a well-formed diagnostic or whose line is past the end of its file, a file with a diagnostic that cannot be parsed for its scope, or a
baseline scan whose count or key digest differs from the spec. ``TY_CONFIG_FILE`` is cleared and user-level config
discovery points at an empty directory for every scan. The spec's counts and digests are written by
``ty_fork_gate.py baseline --write``, never by hand.

Usage:
    ty_fork_gate.py gate [--repo DIR] [--spec FILE] [--ty-bin TY] [--summary FILE]
    ty_fork_gate.py baseline [--repo DIR] [--spec FILE] [--ty-bin TY] [--write]
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[3]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from scripts import lint_diff
from scripts.ci import lint_baseline as lb

SPEC = "tests/ci/ty_fork_gate/ty_fork_baseline.json"
SCHEMA = 2
BASELINES = ("upstream", "fork_line")
# The two baseline commits, pinned in the gate itself: the spec must name exactly these.
BASELINE_SHAS = {
    "upstream": "2e0157dd930767521e3f9ed1a7f61a7b59a0576d",  # v1.0.0
    "fork_line": "b4c388bd4645f6faf6326cf17c3e9d1ec00f7f7a",  # release/v0.23.6-e2e-fixed
}
MODULE_SCOPE = "<module>"
_TY_CONFIG_NAMES = ("ty.toml", ".ty.toml")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_FAILURES = (RuntimeError, ValueError, OSError, UnicodeDecodeError, subprocess.SubprocessError)


class BaselineUnavailable(RuntimeError):
    """The fork baseline cannot be used: the gate fails closed."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        seen: set[str] = set()
        dup = next(k for k, _ in pairs if k in seen or seen.add(k))
        raise BaselineUnavailable(f"duplicate key {dup!r} in the fork ty baseline spec")
    return obj


def load_spec(repo: Path, rel: str, *, for_write: bool = False) -> dict[str, object]:
    try:
        spec = json.loads((repo / rel).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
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
        if sha != BASELINE_SHAS[name]:
            raise BaselineUnavailable(
                f"fork ty baseline spec {rel}: {name}.sha {sha[:12]} is not the commit the gate pins "
                f"({BASELINE_SHAS[name][:12]})"
            )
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
    """sha256 of the ty configuration a scan of ``root`` reads: pyproject's [tool.ty] and every tracked ty.toml. An
    untracked ty config file at ``root`` fails closed: it would change the scan without changing the digest."""
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8-sig"))
    tracked = [os.fsdecode(raw) for raw in lb._git_bytes(root, "ls-files", "-z").split(b"\0") if raw]
    for name in _TY_CONFIG_NAMES:
        if name not in tracked and ((root / name).exists() or (root / name).is_symlink()):
            raise BaselineUnavailable(f"untracked ty config {name} at {root}: remove it before running the gate")
    h = hashlib.sha256(json.dumps(pyproject.get("tool", {}).get("ty"), sort_keys=True).encode("utf-8"))
    for rel in sorted(r for r in tracked if r.rsplit("/", 1)[-1] in _TY_CONFIG_NAMES):
        h.update(b"\0" + os.fsencode(rel) + b"\0" + (root / rel).read_bytes())
    return h.hexdigest()


@contextlib.contextmanager
def isolated_ty_config() -> Iterator[None]:
    """For the scans: no ``TY_CONFIG_FILE``, and user-level config discovery pointed at an empty directory."""
    names = ("TY_CONFIG_FILE", "XDG_CONFIG_HOME", "APPDATA")
    saved = {k: os.environ.get(k) for k in names}
    with tempfile.TemporaryDirectory(prefix="ty-fork-gate-noconfig-") as empty:
        os.environ.pop("TY_CONFIG_FILE", None)
        os.environ["XDG_CONFIG_HOME"] = empty
        os.environ["APPDATA"] = empty
        try:
            yield
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def _validate_report(data: object) -> list[dict]:
    if not isinstance(data, list):
        raise BaselineUnavailable("ty report is not a list")
    for e in data:
        loc = e.get("location") if isinstance(e, dict) else None
        positions = loc.get("positions") if isinstance(loc, dict) else None
        begin = positions.get("begin") if isinstance(positions, dict) else None
        line = begin.get("line") if isinstance(begin, dict) else None
        if not (
            isinstance(e, dict)
            and isinstance(e.get("check_name"), str)
            and isinstance(e.get("description"), str)
            and isinstance(loc, dict)
            and isinstance(loc.get("path"), str)
            and loc["path"]
            and isinstance(line, int)
            and not isinstance(line, bool)
            and line >= 1
        ):
            raise BaselineUnavailable(f"ty report entry is not a well-formed diagnostic: {str(e)[:200]}")
    return data


def _scopes(root: Path, rel: str) -> tuple[list[tuple[int, int, str]], int]:
    """``(scopes, line_count)``: ``(first_line, last_line, qualname)`` of every class and function in ``root/rel``,
    decorators included, and the file's number of lines."""
    try:
        source = (root / rel).read_bytes()
        tree = ast.parse(source, filename=rel)
    except (OSError, SyntaxError, ValueError) as exc:
        raise BaselineUnavailable(f"cannot parse {rel} to find a diagnostic's enclosing scope: {exc}") from exc
    out: list[tuple[int, int, str]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                out.append((first, child.end_lineno or child.lineno, name))
                walk(child, name)
            else:
                walk(child, prefix)

    walk(tree, "")
    return out, len(source.splitlines())


def scope_of(scopes: list[tuple[int, int, str]], line: int) -> str:
    """The innermost scope that contains ``line``: the one that starts last (scopes nest)."""
    inside = [s for s in scopes if s[0] <= line <= s[1]]
    return max(inside, key=lambda s: (s[0], -s[1]))[2] if inside else MODULE_SCOPE


def blocking(raw: str, root: Path) -> list[dict]:
    """The gate's blocking ty diagnostics (lint_diff's normalisation, lint_baseline's default policy), each with the
    enclosing scope of its line in ``root``."""
    data = _validate_report(json.loads(raw))
    ignore, prefixes = frozenset(lb.DEFAULT_TY_IGNORE_RULES), lb.DEFAULT_TY_EXCLUDE_PREFIXES
    entries = [e for e in lint_diff._normalize_ty(data) if lint_diff._is_blocking_ty(e, ignore, prefixes)]
    cache: dict[str, tuple[list[tuple[int, int, str]], int]] = {}
    for e in entries:
        if e["path"] not in cache:
            cache[e["path"]] = _scopes(root, e["path"])
        scopes, line_count = cache[e["path"]]
        line = int(e["line"])
        if line > max(line_count, 1):
            raise BaselineUnavailable(f"diagnostic line {line} is past the end of {e['path']} ({line_count} lines)")
        e["scope"] = scope_of(scopes, line)
    return entries


def key(entry: dict) -> tuple[str, str, str, str]:
    return (str(entry["rule"]), str(entry["path"]), str(entry["scope"]), str(entry["message"]))


def key_digest(entries: list[dict]) -> str:
    rows = sorted(Counter(key(e) for e in entries).items())
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


def classify(baselines: dict[str, list[dict]], head: list[dict]) -> tuple[dict[str, int], list[dict]]:
    """``(counts, failing)``: the n-th HEAD error of a key is excused by each baseline that has at least n of that key;
    it fails when neither baseline does."""
    have = {name: Counter(key(e) for e in baselines[name]) for name in BASELINES}
    seen: Counter[tuple[str, str, str, str]] = Counter()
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
    """The ty command prefix, resolved once: an explicit ``--ty-bin`` becomes one absolute path."""
    if not ty_bin:
        return lb.resolve_ty(repo)
    found = shutil.which(ty_bin) if os.sep not in ty_bin and "/" not in ty_bin else ty_bin
    path = Path(found).resolve() if found else None
    if path is None or not path.is_file():
        raise BaselineUnavailable(f"--ty-bin {ty_bin!r} is not an executable file")
    return [str(path)]


def check_ty(spec: dict[str, object], ty_cmd: list[str]) -> None:
    try:
        probe = subprocess.run(
            [*ty_cmd, "--version"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BaselineUnavailable(f"the gate's ty cannot be run: {exc}") from exc
    parts = probe.stdout.split()
    found = parts[1] if probe.returncode == 0 and len(parts) >= 2 and parts[0] == "ty" else None
    if found != spec["ty_version"]:
        raise BaselineUnavailable(
            f"fork ty baselines need ty {spec['ty_version']}; the gate's ty is {found or 'unknown'} "
            f"(--version exit {probe.returncode})"
        )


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
        return blocking(lb._run_ty(wt, None, ty_cmd, ty_python=ty_python), wt)


def gate(repo: Path, spec_rel: str, ty_bin: str | None) -> tuple[int, str, list[dict]]:
    """``(rc, markdown, failing)``: 0 when every HEAD blocking ty error is in one of the two baselines, 1 when some is
    in neither, 2 when a baseline cannot be used."""
    try:
        spec = load_spec(repo, spec_rel)
        entries: dict[str, dict] = spec["baselines"]  # type: ignore[assignment]
        ty_cmd = _ty_cmd(repo, ty_bin)
        check_ty(spec, ty_cmd)
        scans: dict[str, list[dict]] = {}
        with isolated_ty_config(), lb._ty_analysis_python(None) as ty_python:
            for name in BASELINES:
                scans[name] = scan_baseline(repo, name, entries[name], ty_cmd, ty_python)
                want = entries[name]
                if len(scans[name]) != want["blocking_errors"] or key_digest(scans[name]) != want["key_digest"]:
                    raise BaselineUnavailable(
                        f"the {name} baseline scan ({len(scans[name])} blocking errors, digest "
                        f"{key_digest(scans[name])[:12]}) differs from the spec ({want['blocking_errors']}, "
                        f"{str(want['key_digest'])[:12]})"
                    )
            head = blocking(lb._run_ty(repo, None, ty_cmd, ty_python=ty_python), repo)
    except _FAILURES as exc:
        return 2, f"## ty gate (fork line)\n\n_ty gate failed closed: {exc}_\n", []
    counts, failing = classify(scans, head)
    src = "; ".join(
        f"{name} `{entries[name]['ref']}` (`{str(entries[name]['sha'])[:12]}`) {len(scans[name])}" for name in BASELINES
    )
    out = [f"## ty gate (fork line): HEAD vs upstream OR fork line, ty {spec['ty_version']}\n",
           f"Baselines (blocking errors): {src}.\n",
           f"HEAD {counts['total']} blocking errors by stable key (rule, path, scope, message): excused by upstream "
           f"only {counts['upstream_only']}, by the fork line only {counts['fork_line_only']}, by both "
           f"{counts['both']}; failing {counts['failing']}.\n"]
    if failing:
        out.append(f"### ❌ Blocking ty errors in neither baseline ({len(failing)})\n")
        out.extend(
            f"- `{e['path']}:{e.get('line') or 0}` ({e['scope']}) [{e['rule']}] {e['message']}" for e in failing[:200]
        )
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
        with isolated_ty_config(), lb._ty_analysis_python(None) as ty_python:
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
