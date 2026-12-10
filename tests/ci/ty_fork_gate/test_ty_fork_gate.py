"""Fork line: the blocking ty gate excuses an error only when pure upstream OR the previous fork line has its stable
key (fail-closed)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from scripts.ci import lint_baseline
from tests.ci.lint_baseline.helpers import REPO, _git, _init_repo, _make_fake_tools
from tests.ci.ty_fork_gate import ty_fork_gate

SPEC = ty_fork_gate.SPEC


def _fork_repo(tmp_path: Path) -> tuple[Path, dict[str, str], str]:
    """A repo with two baseline commits and a spec that pins both: the previous fork line (one blocking error, in
    pkg/existing.py) and pure upstream (one blocking error of its own, in pkg/up.py)."""
    repo, fork_sha = _init_repo(tmp_path)
    _, ty_bin = _make_fake_tools(tmp_path)
    (repo / "pkg/existing.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "pkg/up.py").write_text("U = 1  # PLANTED_TY\n", encoding="utf-8")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "pure upstream")
    up_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "pkg/existing.py").write_text("X = 1  # PLANTED_TY\n", encoding="utf-8")
    spec = {
        "schema": 2,
        "purpose": "test",
        "ty_version": lint_baseline.pinned_ty_version(repo),
        "baselines": {
            "upstream": {"ref": "v-upstream", "sha": up_sha},
            "fork_line": {"ref": "release/previous-fork-line", "sha": fork_sha},
        },
    }
    (repo / SPEC).parent.mkdir(parents=True, exist_ok=True)
    (repo / SPEC).write_text(json.dumps(spec), encoding="utf-8")
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "baseline", "--write"]) == 0
    written = json.loads((repo / SPEC).read_text(encoding="utf-8"))["baselines"]
    for name in ty_fork_gate.BASELINES:
        assert written[name]["blocking_errors"] == 1 and re.fullmatch(r"[0-9a-f]{64}", written[name]["key_digest"])
    assert written["upstream"]["key_digest"] != written["fork_line"]["key_digest"]
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "pin the ty gate baselines")
    return repo, {"upstream": up_sha, "fork_line": fork_sha}, ty_bin


def _gate(repo: Path, ty_bin: str) -> int:
    return ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "gate"])


def test_an_error_passes_only_when_upstream_or_the_fork_line_has_its_key(tmp_path, capsys):
    repo, _, ty_bin = _fork_repo(tmp_path)
    # The fork line's error and upstream's error both moved down, plus a warning and a tests/ error: all excused.
    (repo / "pkg/existing.py").write_text("# moved\n# moved\nX = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/up.py").write_text("# moved\nU = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/mod.py").write_text("W = 1  # PLANTED_TY_WARN\ndef ok() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests/test_x.py").write_text("T = 1  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 0

    # Fail first: one deliberately new error fails the gate and is named.
    (repo / "pkg/new.py").write_text("NEW = 1  # PLANTED_TY\n", encoding="utf-8")
    capsys.readouterr()
    assert _gate(repo, ty_bin) == 1
    err = capsys.readouterr().err
    assert "pkg/new.py:1: [invalid-assignment] NEW" in err
    assert "1 new blocking type error(s)" in err

    # Then passing once it is gone.
    (repo / "pkg/new.py").unlink()
    assert _gate(repo, ty_bin) == 0

    # A second copy of a key that each baseline has once is in neither (multiset, not set): fork line, then upstream.
    (repo / "pkg/existing.py").write_text("X = 1  # PLANTED_TY\nX = 2  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1
    (repo / "pkg/existing.py").write_text("X = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/up.py").write_text("U = 1  # PLANTED_TY\nU = 2  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1

    # On a path changed versus upstream, the upstream excuse covers only upstream's own key there.
    (repo / "pkg/up.py").write_text("V = 1  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1

    # The same message under another path is not the baselined error.
    (repo / "pkg/up.py").write_text("U = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/existing.py").write_text("Y = 1\n", encoding="utf-8")
    (repo / "pkg/other.py").write_text("X = 1  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1


def test_classify_counts_each_copy_against_each_baseline():
    def err(path: str, msg: str) -> dict:
        return {"rule": "invalid-assignment", "path": path, "message": msg, "line": 1}

    upstream = [err("a.py", "A"), err("a.py", "A"), err("b.py", "B")]
    fork_line = [err("a.py", "A"), err("c.py", "C")]
    head = [err("a.py", "A")] * 3 + [err("b.py", "B"), err("c.py", "C"), err("c.py", "C"), err("d.py", "D")]
    counts, failing = ty_fork_gate.classify({"upstream": upstream, "fork_line": fork_line}, head)
    # A: copy 1 in both, copy 2 upstream only, copy 3 neither; B upstream only; C copy 1 fork only, copy 2 neither; D.
    assert counts == {"total": 7, "upstream_only": 2, "fork_line_only": 1, "both": 1, "failing": 3}
    assert sorted((e["path"], e["message"]) for e in failing) == [("a.py", "A"), ("c.py", "C"), ("d.py", "D")]


def test_fork_gate_fails_closed(tmp_path, capsys):
    repo, shas, ty_bin = _fork_repo(tmp_path)
    spec_path = repo / SPEC
    good = spec_path.read_text(encoding="utf-8")
    spec = json.loads(good)

    def closed(why: str, doc: object = None) -> None:
        if doc is not None:
            spec_path.write_text(json.dumps(doc), encoding="utf-8")
        capsys.readouterr()
        assert _gate(repo, ty_bin) == 2, why
        assert "fail" in capsys.readouterr().err, why
        spec_path.write_text(good, encoding="utf-8")

    def with_entry(name: str, **change: object) -> dict:
        entry = {k: v for k, v in {**spec["baselines"][name], **change}.items() if v is not None}
        return {**spec, "baselines": {**spec["baselines"], name: entry}}

    spec_path.unlink()
    closed("spec missing")
    spec_path.write_text("{not json", encoding="utf-8")
    closed("spec unreadable")
    closed("spec for another ty version", {**spec, "ty_version": "1.0.9"})
    closed("previous single-baseline schema", {**spec, "schema": 1})
    for name in ty_fork_gate.BASELINES:
        closed(f"{name} baseline missing", {**spec, "baselines": {k: v for k, v in spec["baselines"].items() if k != name}})
        closed(f"{name} commit cannot be read", with_entry(name, sha="0" * 40))
        closed(f"{name} sha abbreviated", with_entry(name, sha=shas[name][:12]))
        closed(f"{name} ref empty", with_entry(name, ref=" "))
        closed(f"{name} scan differs from the recorded count", with_entry(name, blocking_errors=0))
        closed(f"{name} scan differs from the recorded digest", with_entry(name, key_digest="0" * 64))
        closed(f"{name} digest missing", with_entry(name, key_digest=None))
    closed("baselines not an object", {**spec, "baselines": []})
    closed("an extra baseline", {**spec, "baselines": {**spec["baselines"], "extra": spec["baselines"]["upstream"]}})
    # Swapping the two pins keeps every field well formed but no longer matches what each scan recorded.
    closed("pins swapped", {**spec, "baselines": {
        "upstream": {**spec["baselines"]["upstream"], "sha": shas["fork_line"]},
        "fork_line": {**spec["baselines"]["fork_line"], "sha": shas["upstream"]},
    }})

    # A ty binary that is not the pinned version.
    other_ty = Path(ty_bin).with_name("other-ty.py")
    other_ty.write_text(Path(ty_bin).read_text(encoding="utf-8").replace("ty 1.1.0", "ty 1.0.9"), encoding="utf-8")
    other_ty.chmod(0o755)
    capsys.readouterr()
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", str(other_ty), "gate"]) == 2
    # ... nor with a spec rescanned by that other version: the spec must be for the version the gate pins.
    spec_path.write_text(json.dumps({**spec, "ty_version": "1.0.9"}), encoding="utf-8")
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", str(other_ty), "gate"]) == 2
    spec_path.write_text(good, encoding="utf-8")

    # A ty configuration on HEAD that differs from the baseline commits'.
    pyproject = repo / "pyproject.toml"
    original = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(original.replace('redundant-cast = "ignore"', 'redundant-cast = "error"'), encoding="utf-8")
    assert pyproject.read_text(encoding="utf-8") != original
    assert _gate(repo, ty_bin) == 2
    pyproject.write_text(original, encoding="utf-8")
    assert _gate(repo, ty_bin) == 0


def test_the_gate_summary_counts_the_excuses_and_names_the_failing_error(tmp_path):
    repo, _, ty_bin = _fork_repo(tmp_path)
    (repo / "pkg/new.py").write_text("NEW = 1  # PLANTED_TY\n", encoding="utf-8")
    summary = tmp_path / "summary.md"
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "gate", "--summary", str(summary)]) == 1
    text = summary.read_text(encoding="utf-8")
    assert "ty gate (fork line): HEAD vs upstream OR fork line" in text
    assert "upstream `v-upstream`" in text and "fork_line `release/previous-fork-line`" in text
    assert ("HEAD 3 blocking errors by stable key (rule, path, message): excused by upstream only 1, by the fork line "
            "only 1, by both 0; failing 1.") in text
    assert "`pkg/new.py:1` [invalid-assignment] NEW" in text


def test_lint_runs_the_fork_gate_as_a_blocking_step_and_the_spec_pins_upstream_and_the_previous_fork_line():
    jobs = yaml.safe_load((REPO / ".github/workflows/lint.yml").read_text(encoding="utf-8"))["jobs"]
    steps = [s for job in jobs.values() for s in job.get("steps", [])]
    gate = [s for s in steps if "tests/ci/ty_fork_gate/ty_fork_gate.py gate" in str(s.get("run", ""))]
    assert len(gate) == 1
    assert "continue-on-error" not in gate[0]
    assert gate[0]["if"] == "${{ !cancelled() && steps.base.outcome == 'success' }}"
    report = [s for s in steps if "lint_baseline.py diff" in str(s.get("run", ""))]
    assert len(report) == 1 and report[0]["if"] == gate[0]["if"]
    spec = ty_fork_gate.load_spec(REPO, SPEC)
    assert spec["baselines"]["fork_line"]["ref"] == "release/v0.23.6-e2e-fixed"
    assert spec["baselines"]["upstream"]["ref"] == "v1.0.0"
    assert spec["ty_version"] == lint_baseline.pinned_ty_version(REPO)
