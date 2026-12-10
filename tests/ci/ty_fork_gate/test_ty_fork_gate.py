"""Fork line: the blocking ty gate compares HEAD with the previous fork line's ty result (stable key, fail-closed)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from scripts.ci import lint_baseline
from tests.ci.lint_baseline.helpers import REPO, _git, _init_repo, _make_fake_tools
from tests.ci.ty_fork_gate import ty_fork_gate

SPEC = ty_fork_gate.SPEC


def _fork_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose first commit is the 'previous fork line' (one blocking error) and whose spec pins it."""
    repo, fork_sha = _init_repo(tmp_path)
    _, ty_bin = _make_fake_tools(tmp_path)
    spec = {
        "schema": 1,
        "purpose": "test",
        "baseline_ref": "release/previous-fork-line",
        "baseline_sha": fork_sha,
        "ty_version": lint_baseline.pinned_ty_version(repo),
    }
    (repo / SPEC).parent.mkdir(parents=True, exist_ok=True)
    (repo / SPEC).write_text(json.dumps(spec), encoding="utf-8")
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "baseline", "--write"]) == 0
    written = json.loads((repo / SPEC).read_text(encoding="utf-8"))
    assert written["blocking_errors"] == 1 and re.fullmatch(r"[0-9a-f]{64}", written["key_digest"])
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "pin the fork baseline")
    return repo, fork_sha, ty_bin


def _gate(repo: Path, ty_bin: str) -> int:
    return ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "gate"])


def test_fork_gate_grandfathers_the_previous_line_by_stable_key_and_fails_a_new_error(tmp_path, capsys):
    repo, _, ty_bin = _fork_repo(tmp_path)
    # The baselined error moved down two lines, plus a warning and a tests/ error: no new blocking error.
    (repo / "pkg/existing.py").write_text("# moved\n# moved\nX = 1  # PLANTED_TY\n", encoding="utf-8")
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

    # A second copy of a baselined key is new (multiset, not set).
    (repo / "pkg/existing.py").write_text("X = 1  # PLANTED_TY\nX = 2  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1

    # The same message under another path or rule is not the baselined error.
    (repo / "pkg/existing.py").write_text("Y = 1\n", encoding="utf-8")
    (repo / "pkg/other.py").write_text("X = 1  # PLANTED_TY\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1


def test_fork_gate_fails_closed(tmp_path, capsys):
    repo, fork_sha, ty_bin = _fork_repo(tmp_path)
    spec_path = repo / SPEC
    good = spec_path.read_text(encoding="utf-8")
    spec = json.loads(good)

    def closed(why: str) -> None:
        capsys.readouterr()
        assert _gate(repo, ty_bin) == 2, why
        assert "fail" in capsys.readouterr().err, why
        spec_path.write_text(good, encoding="utf-8")

    spec_path.unlink()
    closed("spec missing")
    spec_path.write_text("{not json", encoding="utf-8")
    closed("spec unreadable")
    spec_path.write_text(json.dumps({**spec, "ty_version": "1.0.9"}), encoding="utf-8")
    closed("spec for another ty version")
    spec_path.write_text(json.dumps({**spec, "baseline_sha": "0" * 40}), encoding="utf-8")
    closed("baseline commit cannot be read")
    spec_path.write_text(json.dumps({**spec, "baseline_sha": fork_sha[:12]}), encoding="utf-8")
    closed("abbreviated baseline sha")
    spec_path.write_text(json.dumps({**spec, "blocking_errors": 0}), encoding="utf-8")
    closed("baseline scan differs from the recorded count")
    spec_path.write_text(json.dumps({**spec, "key_digest": "0" * 64}), encoding="utf-8")
    closed("baseline scan differs from the recorded digest")
    spec_path.write_text(json.dumps({k: v for k, v in spec.items() if k != "key_digest"}), encoding="utf-8")
    closed("digest missing")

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

    # A ty configuration on HEAD that differs from the baseline commit's.
    pyproject = repo / "pyproject.toml"
    original = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(original.replace('redundant-cast = "ignore"', 'redundant-cast = "error"'), encoding="utf-8")
    assert pyproject.read_text(encoding="utf-8") != original
    assert _gate(repo, ty_bin) == 2
    pyproject.write_text(original, encoding="utf-8")
    assert _gate(repo, ty_bin) == 0


def test_the_gate_summary_names_the_new_error(tmp_path):
    repo, _, ty_bin = _fork_repo(tmp_path)
    (repo / "pkg/new.py").write_text("NEW = 1  # PLANTED_TY\n", encoding="utf-8")
    summary = tmp_path / "summary.md"
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "gate", "--summary", str(summary)]) == 1
    text = summary.read_text(encoding="utf-8")
    assert "ty gate (fork line): HEAD vs `release/previous-fork-line`" in text
    assert "`pkg/new.py:1` [invalid-assignment] NEW" in text


def test_lint_runs_the_fork_gate_as_a_blocking_step_and_the_spec_pins_the_previous_fork_line():
    jobs = yaml.safe_load((REPO / ".github/workflows/lint.yml").read_text(encoding="utf-8"))["jobs"]
    steps = [s for job in jobs.values() for s in job.get("steps", [])]
    gate = [s for s in steps if "tests/ci/ty_fork_gate/ty_fork_gate.py gate" in str(s.get("run", ""))]
    assert len(gate) == 1
    assert "continue-on-error" not in gate[0]
    assert gate[0]["if"] == "${{ !cancelled() && steps.base.outcome == 'success' }}"
    report = [s for s in steps if "lint_baseline.py diff" in str(s.get("run", ""))]
    assert len(report) == 1 and report[0]["if"] == gate[0]["if"]
    spec = ty_fork_gate.load_spec(REPO, SPEC)
    assert spec["baseline_ref"] == "release/v0.23.6-e2e-fixed"
    assert spec["ty_version"] == lint_baseline.pinned_ty_version(REPO)
