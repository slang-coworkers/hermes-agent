"""Fork line: the blocking ty gate excuses an error only when pure upstream OR the previous fork line has its stable
key (rule, path, enclosing scope, message), and fails closed."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from scripts.ci import lint_baseline
from tests.ci.lint_baseline.helpers import REPO, _git, _init_repo, _make_fake_tools
from tests.ci.ty_fork_gate import ty_fork_gate

SPEC = ty_fork_gate.SPEC
FORK_LINE_SRC = "def first() -> None:\n    S = 1  # PLANTED_TY\n\n\ndef second() -> None:\n    pass\n"


def _wrapped_ty(tmp_path: Path, ty_bin: str) -> str:
    """The fake ty behind a wrapper driven by marker files in the scanned directory (HEAD only; the baseline
    worktrees never have them): RECORD_ENV, EMIT_NULL, RULE_SWAP; and VERSION_FAILS beside the wrapper."""
    wrapper = Path(ty_bin).with_name("wrapped-ty.py")
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, subprocess, sys\n"
        f"real, here = {ty_bin!r}, pathlib.Path(__file__).parent\n"
        "args, cwd = sys.argv[1:], pathlib.Path.cwd()\n"
        "if '--version' in args:\n"
        "    print('ty 1.1.0')\n"
        "    sys.exit(1 if (here / 'VERSION_FAILS').exists() else 0)\n"
        "if (cwd / 'RECORD_ENV').exists():\n"
        "    keys = ('TY_CONFIG_FILE', 'XDG_CONFIG_HOME')\n"
        "    (cwd / 'ENV_SEEN.json').write_text(json.dumps({k: os.environ.get(k) for k in keys}))\n"
        "data = json.loads(subprocess.run([sys.executable, real, *args], capture_output=True, text=True,\n"
        "                                 check=True).stdout)\n"
        "if (cwd / 'EMIT_NULL').exists():\n"
        "    data = [None]\n"
        "if (cwd / 'LINE_PAST_END').exists():\n"
        "    for e in data:\n"
        "        if e['location']['path'] == 'pkg/existing.py':\n"
        "            e['location']['positions']['begin']['line'] = 999\n"
        "if (cwd / 'POSITIONS_LIST').exists():\n"
        "    data[0]['location']['positions'] = [1]\n"
        "if (cwd / 'RULE_SWAP').exists():\n"
        "    for e in data:\n"
        "        if e['location']['path'] == 'pkg/existing.py':\n"
        "            e['check_name'] = 'invalid-return-type'\n"
        "print(json.dumps(data))\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return str(wrapper)


def _fork_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str], str]:
    """A repo with two baseline commits, pinned in the gate (BASELINE_SHAS) and in the spec:

    - the previous fork line: one blocking error at module level (pkg/existing.py) and one inside first() (pkg/sites.py);
    - pure upstream: one blocking error of its own (pkg/up.py), none in pkg/existing.py, no pkg/sites.py.
    """
    repo, _ = _init_repo(tmp_path)
    (repo / "pkg/sites.py").write_text(FORK_LINE_SRC, encoding="utf-8")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "previous fork line")
    fork_sha = _git(repo, "rev-parse", "HEAD")
    _, ty_bin = _make_fake_tools(tmp_path)
    ty_bin = _wrapped_ty(tmp_path, ty_bin)
    (repo / "pkg/existing.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "pkg/sites.py").unlink()
    (repo / "pkg/up.py").write_text("U = 1  # PLANTED_TY\n", encoding="utf-8")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "pure upstream")
    up_sha = _git(repo, "rev-parse", "HEAD")
    shas = {"upstream": up_sha, "fork_line": fork_sha}
    monkeypatch.setattr(ty_fork_gate, "BASELINE_SHAS", dict(shas), raising=False)
    (repo / "pkg/existing.py").write_text("X = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/sites.py").write_text(FORK_LINE_SRC, encoding="utf-8")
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
    assert written["upstream"]["blocking_errors"] == 1 and written["fork_line"]["blocking_errors"] == 2
    for name in ty_fork_gate.BASELINES:
        assert re.fullmatch(r"[0-9a-f]{64}", written[name]["key_digest"])
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "pin the ty gate baselines")
    return repo, shas, ty_bin


def _gate(repo: Path, ty_bin: str) -> int:
    return ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "gate"])


def test_an_error_passes_only_when_upstream_or_the_fork_line_has_its_key(tmp_path, capsys, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    # Every baselined error moved down, plus a warning and a tests/ error: all excused.
    (repo / "pkg/existing.py").write_text("# moved\n# moved\nX = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/up.py").write_text("# moved\nU = 1  # PLANTED_TY\n", encoding="utf-8")
    (repo / "pkg/sites.py").write_text("# moved\n" + FORK_LINE_SRC, encoding="utf-8")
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


def test_the_same_message_at_another_site_in_the_file_is_not_the_baselined_error(tmp_path, capsys, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    sites = repo / "pkg/sites.py"
    # Moved inside first(): still the baselined error.
    sites.write_text("def first() -> None:\n    pass\n    pass\n    S = 1  # PLANTED_TY\n\n\ndef second() -> None:\n"
                     "    pass\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 0
    # Fixed in first() and the same error added in second(): a new error at another site.
    sites.write_text("def first() -> None:\n    pass\n\n\ndef second() -> None:\n    S = 1  # PLANTED_TY\n",
                     encoding="utf-8")
    capsys.readouterr()
    assert _gate(repo, ty_bin) == 1
    assert "pkg/sites.py:6: [invalid-assignment] S" in capsys.readouterr().err
    # ... and at module level.
    sites.write_text("S = 1  # PLANTED_TY\n\n\ndef first() -> None:\n    pass\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1


def test_only_the_rule_differs_is_a_new_error(tmp_path, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    assert _gate(repo, ty_bin) == 0
    (repo / "RULE_SWAP").write_text("", encoding="utf-8")
    assert _gate(repo, ty_bin) == 1


def test_scope_of_names_the_innermost_class_or_function(tmp_path):
    src = (
        "X = 1\n"  # 1
        "class A:\n"  # 2
        "    @staticmethod\n"  # 3
        "    def m() -> None:\n"  # 4
        "        def inner() -> None:\n"  # 5
        "            pass\n"  # 6
        "        y = 1\n"  # 7
        "    z = 2\n"  # 8
        "async def f() -> None:\n"  # 9
        "    pass\n"  # 10
        "w = 3\n"  # 11
    )
    (tmp_path / "m.py").write_text(src, encoding="utf-8")
    scopes, line_count = ty_fork_gate._scopes(tmp_path, "m.py")
    assert line_count == 11
    got = {line: ty_fork_gate.scope_of(scopes, line) for line in range(1, 12)}
    assert got == {1: "<module>", 2: "A", 3: "A.m", 4: "A.m", 5: "A.m.inner", 6: "A.m.inner", 7: "A.m", 8: "A",
                   9: "f", 10: "f", 11: "<module>"}


def test_classify_counts_each_copy_against_each_baseline():
    def err(path: str, msg: str, scope: str = "<module>") -> dict:
        return {"rule": "invalid-assignment", "path": path, "scope": scope, "message": msg, "line": 1}

    upstream = [err("a.py", "A"), err("a.py", "A"), err("b.py", "B"), err("e.py", "E"), err("e.py", "E")]
    fork_line = [err("a.py", "A"), err("c.py", "C")]
    head = [err("a.py", "A")] * 3 + [err("b.py", "B"), err("c.py", "C"), err("c.py", "C"), err("d.py", "D"),
                                     err("e.py", "E"), err("e.py", "E", scope="g")]
    counts, failing = ty_fork_gate.classify({"upstream": upstream, "fork_line": fork_line}, head)
    # A: copy 1 in both, copy 2 upstream only, copy 3 neither; B upstream only; C copy 1 fork only, copy 2 neither; D;
    # E at module level upstream only, while E in g() is another site, so neither (upstream's second E is not it).
    assert counts == {"total": 9, "upstream_only": 3, "fork_line_only": 1, "both": 1, "failing": 4}
    assert sorted((e["path"], e["message"], e["scope"]) for e in failing) == [
        ("a.py", "A", "<module>"), ("c.py", "C", "<module>"), ("d.py", "D", "<module>"), ("e.py", "E", "g")]


def test_fork_gate_fails_closed(tmp_path, capsys, monkeypatch):
    repo, shas, ty_bin = _fork_repo(tmp_path, monkeypatch)
    spec_path = repo / SPEC
    good = spec_path.read_text(encoding="utf-8")
    spec = json.loads(good)

    def closed(why: str, doc: object = None, text: str | None = None) -> None:
        if doc is not None:
            spec_path.write_text(json.dumps(doc), encoding="utf-8")
        if text is not None:
            spec_path.write_text(text, encoding="utf-8")
        capsys.readouterr()
        assert _gate(repo, ty_bin) == 2, why
        assert "fail" in capsys.readouterr().err, why
        spec_path.write_text(good, encoding="utf-8")

    def with_entry(name: str, **change: object) -> dict:
        entry = {k: v for k, v in {**spec["baselines"][name], **change}.items() if v is not None}
        return {**spec, "baselines": {**spec["baselines"], name: entry}}

    spec_path.unlink()
    closed("spec missing")
    closed("spec unreadable", text="{not json")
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
    closed("pins swapped", {**spec, "baselines": {
        "upstream": {**spec["baselines"]["upstream"], "sha": shas["fork_line"]},
        "fork_line": {**spec["baselines"]["fork_line"], "sha": shas["upstream"]},
    }})

    # Duplicate keys: the reviewed text and what the gate reads could differ.
    dup_top = good.replace('"baselines": {', '"baselines": {"upstream": null, ', 1)
    assert dup_top != good and json.loads(dup_top) == spec
    closed("duplicate baseline key", text=dup_top)
    dup_inner = good.replace(f'"sha": "{shas["fork_line"]}"', f'"sha": "{"0" * 40}", "sha": "{shas["fork_line"]}"', 1)
    assert dup_inner != good and json.loads(dup_inner) == spec
    closed("duplicate key inside a baseline", text=dup_inner)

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


def test_a_baseline_sha_other_than_the_gates_pin_fails_closed(tmp_path, capsys, monkeypatch):
    repo, shas, ty_bin = _fork_repo(tmp_path, monkeypatch)
    # Another readable commit, with the spec's count and digest rewritten for it by the tool itself.
    (repo / "pkg/extra.py").write_text("E = 1  # PLANTED_TY\n", encoding="utf-8")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-q", "-m", "a later commit carrying a new error")
    later = _git(repo, "rev-parse", "HEAD")
    spec_path = repo / SPEC
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    for name in ty_fork_gate.BASELINES:
        moved = {**spec, "baselines": {**spec["baselines"], name: {**spec["baselines"][name], "sha": later}}}
        spec_path.write_text(json.dumps(moved), encoding="utf-8")
        assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "baseline", "--write"]) == 2, name
        # Even with a count and digest that match a scan of that commit.
        monkeypatch.setattr(ty_fork_gate, "BASELINE_SHAS", {**shas, name: later})
        assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "baseline", "--write"]) == 0, name
        monkeypatch.setattr(ty_fork_gate, "BASELINE_SHAS", dict(shas))
        capsys.readouterr()
        assert _gate(repo, ty_bin) == 2, name
        assert "not the commit the gate pins" in capsys.readouterr().err, name
    # The constant pins the real spec's two commits.
    monkeypatch.undo()
    real = ty_fork_gate.load_spec(REPO, SPEC)["baselines"]
    assert {n: real[n]["sha"] for n in ty_fork_gate.BASELINES} == ty_fork_gate.BASELINE_SHAS


def test_scans_ignore_outside_ty_config_and_fail_closed_on_an_untracked_one(tmp_path, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    monkeypatch.setenv("TY_CONFIG_FILE", str(tmp_path / "elsewhere.toml"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    (repo / "RECORD_ENV").write_text("", encoding="utf-8")
    assert _gate(repo, ty_bin) == 0
    seen = json.loads((repo / "ENV_SEEN.json").read_text(encoding="utf-8"))
    assert seen["TY_CONFIG_FILE"] is None
    assert seen["XDG_CONFIG_HOME"] and seen["XDG_CONFIG_HOME"] != str(tmp_path / "user-config")
    assert not Path(seen["XDG_CONFIG_HOME"]).exists()  # an empty temporary directory, gone after the gate
    # An untracked ty config at HEAD's root would change the scan without changing the config digest.
    for name in ("ty.toml", ".ty.toml"):
        (repo / name).write_text("[rules]\n", encoding="utf-8")
        assert _gate(repo, ty_bin) == 2, name
        (repo / name).unlink()
        # ... and so does a dangling symlink by that name.
        (repo / name).symlink_to("missing.toml")
        assert not (repo / name).exists()
        assert _gate(repo, ty_bin) == 2, f"dangling {name}"
        (repo / name).unlink()
    assert _gate(repo, ty_bin) == 0


def test_a_malformed_report_or_an_unparsable_file_fails_closed(tmp_path, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    (repo / "EMIT_NULL").write_text("", encoding="utf-8")
    assert _gate(repo, ty_bin) == 2
    (repo / "EMIT_NULL").unlink()
    # A grandfathered module-level error reported past the end of its one-line file is not that error.
    (repo / "LINE_PAST_END").write_text("", encoding="utf-8")
    assert _gate(repo, ty_bin) == 2
    (repo / "LINE_PAST_END").unlink()
    # positions as a list is not a diagnostic: exit 2, not a traceback.
    (repo / "POSITIONS_LIST").write_text("", encoding="utf-8")
    assert _gate(repo, ty_bin) == 2
    (repo / "POSITIONS_LIST").unlink()
    (repo / "pkg/broken.py").write_text("B = 1  # PLANTED_TY\ndef (:\n", encoding="utf-8")
    assert _gate(repo, ty_bin) == 2
    (repo / "pkg/broken.py").unlink()
    assert _gate(repo, ty_bin) == 0


def test_ty_bin_resolves_once_and_its_version_probe_must_succeed(tmp_path, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    # A relative --ty-bin resolves against the caller's directory, not each scan's worktree.
    monkeypatch.chdir(Path(ty_bin).parent)
    assert _gate(repo, "./" + Path(ty_bin).name) == 0
    assert _gate(repo, "./no-such-ty.py") == 2
    # A probe that prints the right version but exits non-zero is not that ty.
    (Path(ty_bin).parent / "VERSION_FAILS").write_text("", encoding="utf-8")
    assert _gate(repo, ty_bin) == 2


def test_the_gate_summary_counts_the_excuses_and_names_the_failing_error(tmp_path, monkeypatch):
    repo, _, ty_bin = _fork_repo(tmp_path, monkeypatch)
    (repo / "pkg/new.py").write_text("NEW = 1  # PLANTED_TY\n", encoding="utf-8")
    summary = tmp_path / "summary.md"
    assert ty_fork_gate.main(["--repo", str(repo), "--ty-bin", ty_bin, "gate", "--summary", str(summary)]) == 1
    text = summary.read_text(encoding="utf-8")
    assert "ty gate (fork line): HEAD vs upstream OR fork line" in text
    assert "upstream `v-upstream`" in text and "fork_line `release/previous-fork-line`" in text
    assert ("HEAD 4 blocking errors by stable key (rule, path, scope, message): excused by upstream only 1, by the "
            "fork line only 2, by both 0; failing 1.") in text
    assert "`pkg/new.py:1` (<module>) [invalid-assignment] NEW" in text


def test_lint_runs_the_fork_gate_on_every_pull_request_and_the_spec_pins_upstream_and_the_previous_fork_line():
    jobs = YAML(typ="safe").load((REPO / ".github/workflows/lint.yml").read_text(encoding="utf-8"))["jobs"]
    steps = [s for job in jobs.values() for s in job.get("steps", [])]
    gate = [s for s in steps if "tests/ci/ty_fork_gate/ty_fork_gate.py gate" in str(s.get("run", ""))]
    assert len(gate) == 1
    assert "continue-on-error" not in gate[0]
    # Not behind the Python-lane path filter or the PR-base report: any pull request runs it.
    assert gate[0]["if"] == "${{ !cancelled() && steps.setup.outcome == 'success' && inputs.event_name == 'pull_request' }}"
    lint = next(job for job in jobs.values() if gate[0] in job.get("steps", []))
    assert "inputs.event_name == 'pull_request'" in lint["if"]
    spec = ty_fork_gate.load_spec(REPO, SPEC)
    assert spec["baselines"]["fork_line"]["ref"] == "release/v0.23.6-e2e-fixed"
    assert spec["baselines"]["upstream"]["ref"] == "v1.0.0"
    assert spec["ty_version"] == lint_baseline.pinned_ty_version(REPO)
