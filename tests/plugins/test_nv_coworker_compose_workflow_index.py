"""nv-coworker-compose: the SOUL.md workflow index (`workflow_index`) and the Phase-A source checks.

A role opts in with the key `workflow_index` on its type or a spine (`{}` counts); the fleet key
`workflow_index: required` opts in every role. An opted-in role's SOUL.md gets a `## Workflows` section: one row
per workflow with its "use when" trigger and the role skills it uses, then the role's other skills. No bodies:
workflows and skills still load on demand. Without the keys the SOUL.md is byte-for-byte what it was.

Every error is raised in Phase A, before any profile is written: a missing or partial index, an entry for a
workflow the role does not have, a `uses` skill the role does not have, an unsafe `when`, an unknown trait, a
missing skill/workflow/overlay file, a malformed overlay, two sources that install into the same skills/<name>.
"""

from __future__ import annotations

import importlib
import shutil
from pathlib import Path

import pytest
import hermes_yaml as yaml  # Hermes >= 0.22 ships no PyYAML (ruamel-backed safe_load/safe_dump)

from hermes_cli.plugins import PluginManager

pytestmark = pytest.mark.platforms("linux")

PLUGIN_KEY = "nv-coworker-compose"
PLUGINS_SRC = Path(__file__).resolve().parents[2] / "plugins"
LEAD = ("Before you act on a task, load the workflow that matches it (`skill_view` with its name) "
        "and follow its steps. When none matches, follow your other instructions.")


@pytest.fixture
def module(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)
    shutil.copytree(PLUGINS_SRC / PLUGIN_KEY, home / "plugins" / PLUGIN_KEY)
    (home / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": [PLUGIN_KEY]}}), encoding="utf-8")
    (tmp_path / "bundled").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "bundled"))
    manager = PluginManager()
    manager.discover_and_load()
    entry = manager._plugins[PLUGIN_KEY]
    assert entry.enabled is True and entry.error is None and entry.module is not None
    return entry.module


def _skill(root: Path, name: str, front_name: str | None = None) -> None:
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "SKILL.md").write_text(
        f"---\nname: {front_name or name}\ndescription: {name} body\n---\n# {name}\nSteps.\n", encoding="utf-8")


def _indexed_spec() -> dict:
    """builder: skills a, b, c + workflows build, ship; reviewer: skill c + workflow review.
    The spine indexes `build` and `review`; each type indexes the rest (and builder overrides `build`)."""
    terminal = {"backend": "docker", "docker_image": "hermes-sandbox:pinned", "container_persistent": False}
    return {
        "workspace_root": "/data/coworkers", "install_surfaces": [], "orchestrator_profile": "builder",
        "default_profile": "default", "workflow_index": "required",
        "spines": {"base": {"source": "spines/base.yaml"}},
        "types": {
            "builder": {
                "extends": ["base"], "identity": "BUILDER", "context": ["ctx"], "invariants": ["inv"],
                "config": {"terminal": dict(terminal)},
                "skills": ["skill-a", "skill-b", "skill-c"], "workflows": ["build", "ship"],
                "workflow_index": {
                    "build": {"when": "a build card arrives.", "uses": ["skill-b", "skill-a"]},
                    "ship": {"when": "the build is green", "uses": []},
                },
            },
            "reviewer": {
                "extends": ["base"], "identity": "REVIEWER", "config": {"terminal": dict(terminal)},
                "skills": ["skill-c"], "workflows": ["review"],
            },
        },
    }


def _spine() -> dict:
    return {"workflow_index": {
        "build": {"when": "SPINE build trigger", "uses": ["skill-a"]},
        "review": {"when": "a review card arrives", "uses": ["skill-c"]},
    }}


def _write(tmp_path: Path, spec: dict, spine: dict | None = None, overlays: dict | None = None,
           skip: tuple[str, ...] = ()) -> Path:
    d = tmp_path / "spec"
    for name in ("skill-a", "skill-b", "skill-c", "skill-d"):
        if name not in skip:
            _skill(d / "skills", name)
    for name in ("build", "ship", "review"):
        if name not in skip:
            _skill(d / "workflows", name)
    (d / "spines").mkdir(parents=True, exist_ok=True)
    (d / "spines" / "base.yaml").write_text(yaml.safe_dump(_spine() if spine is None else spine), encoding="utf-8")
    for oname, body in (overlays or {}).items():
        (d / "overlays").mkdir(exist_ok=True)
        (d / "overlays" / f"{oname}.yaml").write_text(body, encoding="utf-8")
    (d / "coworker-types.yaml").write_text(yaml.safe_dump(spec), encoding="utf-8")
    return d / "coworker-types.yaml"


def _soul(pdir: str) -> str:
    from agent.prompt_builder import load_soul_md

    loaded = load_soul_md(home_override=Path(pdir))
    assert loaded is not None
    return loaded


def _section(soul: str) -> list[str]:
    lines = soul.splitlines()
    start = lines.index("## Workflows")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return [ln for ln in lines[start:end] if ln]


def test_required_index_renders_one_exact_row_per_workflow(module, tmp_path):
    rendered = module.compose(str(_write(tmp_path, _indexed_spec())), str(tmp_path / "out"))
    builder = _soul(rendered["builder"])
    assert _section(builder) == [
        "## Workflows", LEAD,
        "- `build`: use when a build card arrives. Uses: `skill-b`, `skill-a`.",  # the type entry beats the spine's
        "- `ship`: use when the build is green. Uses: no other skill.",
        "Other skills on this role: `skill-c`.",
    ]
    # after the role's Context and Invariants, no body text
    assert builder.index("## Invariants") < builder.index("## Workflows")
    assert "Steps." not in builder
    reviewer = _soul(rendered["reviewer"])
    assert _section(reviewer) == [  # the spine entry applies where the role has the workflow; `build` is ignored
        "## Workflows", LEAD, "- `review`: use when a review card arrives. Uses: `skill-c`.",
    ]
    # every name the index gives is a skill the profile installs, under that frontmatter name
    for pdir, names in ((rendered["builder"], ["build", "ship", "skill-a", "skill-b", "skill-c"]),
                        (rendered["reviewer"], ["review", "skill-c"])):
        for name in names:
            text = (Path(pdir) / "skills" / name / "SKILL.md").read_text(encoding="utf-8-sig")
            assert text.startswith(f"---\nname: {name}\n"), (pdir, name)


def test_no_index_keys_leave_the_soul_unchanged(module, tmp_path):
    spec = _indexed_spec()
    del spec["workflow_index"]
    del spec["types"]["builder"]["workflow_index"]
    rendered = module.compose(str(_write(tmp_path, spec, spine={})), str(tmp_path / "out"))
    soul = (Path(rendered["builder"]) / "SOUL.md").read_text(encoding="utf-8-sig")
    assert soul == "# builder\n\nBUILDER\n\n## Context\n- ctx\n\n## Invariants\n- inv\n"


def test_plugin_skill_is_indexed_under_its_install_name(module, tmp_path):
    # compose reads `<plugin>:<skill>` from its sibling plugin dir
    shutil.copytree(PLUGINS_SRC / "nv-ingress" / "skills" / "ci-gate",
                    tmp_path / "hermes-home" / "plugins" / "nv-ingress" / "skills" / "ci-gate")
    spec = _indexed_spec()
    spec["types"]["builder"]["skills"].append("nv-ingress:ci-gate")
    spec["types"]["builder"]["workflow_index"]["ship"]["uses"] = ["nv-ingress:ci-gate"]
    rendered = module.compose(str(_write(tmp_path, spec)), str(tmp_path / "out"))
    assert "- `ship`: use when the build is green. Uses: `ci-gate`." in _section(_soul(rendered["builder"]))
    assert (Path(rendered["builder"]) / "skills" / "ci-gate" / "SKILL.md").is_file()


def _mutate(path: str, value):
    """Set (or with value=KeyError, delete) a dotted path in a fresh indexed spec."""
    spec = _indexed_spec()
    *parents, leaf = path.split(".")
    node = spec
    for key in parents:
        node = node[key]
    if value is KeyError:
        del node[leaf]
    else:
        node[leaf] = value
    return spec


BUILD = "types.builder.workflow_index.build"
ERRORS = [
    ("fleet flag not 'required'", _mutate("workflow_index", "yes"), "workflow_index must be 'required'"),
    ("type index null", _mutate("types.builder.workflow_index", None), "workflow_index must be a mapping"),
    ("partial index", _mutate("types.builder.workflow_index.ship", KeyError), "no entry for workflow(s) ['ship']"),
    ("required, role has none", _mutate("types.builder.workflow_index", KeyError),
     "no entry for workflow(s) ['ship']"),
    ("type entry for an absent workflow",
     _mutate("types.builder.workflow_index.review", {"when": "x", "uses": []}), "which is not one of its workflows"),
    ("entry without uses", _mutate(BUILD, {"when": "x"}), "exactly the keys 'when' and 'uses'"),
    ("entry with an unknown key", _mutate(BUILD, {"when": "x", "uses": [], "skills": []}),
     "exactly the keys 'when' and 'uses'"),
    ("uses not a list", _mutate(BUILD, {"when": "x", "uses": "skill-a"}), "'uses' must be a list"),
    ("uses a skill the role lacks", _mutate(BUILD, {"when": "x", "uses": ["skill-d"]}), "not among its skills"),
    ("uses a workflow", _mutate(BUILD, {"when": "x", "uses": ["ship"]}), "not among its skills"),
    ("empty when", _mutate(BUILD, {"when": " . ", "uses": []}), "'when' must be a non-empty string"),
    ("when not a string", _mutate(BUILD, {"when": 3, "uses": []}), "'when' must be a non-empty string"),
    ("when too long", _mutate(BUILD, {"when": "x" * 301, "uses": []}), "longer than 300"),
    ("when with a backtick", _mutate(BUILD, {"when": "run `rm`", "uses": []}), "U+0060"),
    ("when with a newline", _mutate(BUILD, {"when": "a\n## Injected", "uses": []}), "U+000A"),
    ("when with a line separator", _mutate(BUILD, {"when": "a\u2028b", "uses": []}), "U+2028"),
    ("when with a zero-width space", _mutate(BUILD, {"when": "a\u200bb", "uses": []}), "U+200B"),
    ("when with a bidi override", _mutate(BUILD, {"when": "a\u202eb", "uses": []}), "U+202E"),
    ("when ending in a line separator", _mutate(BUILD, {"when": "a build card arrives\u2028", "uses": []}), "U+2028"),
    ("when starting with a zero-width space", _mutate(BUILD, {"when": "\u200ba build card", "uses": []}), "U+200B"),
    ("when ending in a newline", _mutate(BUILD, {"when": "a build card arrives\n", "uses": []}), "U+000A"),
    ("unknown trait", _mutate("types.builder.traits", {"no_such_trait": True}), "unsupported trait 'no_such_trait'"),
    ("skill and workflow install as one dir", _mutate("types.builder.skills", ["skill-a", "skill-b", "skill-c", "ship"]),
     "both install as skills/ship"),
]


@pytest.mark.parametrize("case,spec,message", ERRORS, ids=[e[0] for e in ERRORS])
def test_bad_index_fails_before_any_profile_is_written(module, tmp_path, case, spec, message):
    if case == "skill and workflow install as one dir":
        _skill(tmp_path / "spec" / "skills", "ship")
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError) as err:
        module.compose(str(_write(tmp_path, spec)), str(out))
    assert message in str(err.value)
    assert not out.exists() or list(out.iterdir()) == []


def test_bad_index_on_a_spine_no_type_extends_fails(module, tmp_path):
    spec = _indexed_spec()
    spec["spines"]["orphan"] = {"source": "spines/orphan.yaml"}
    path = _write(tmp_path, spec)
    (tmp_path / "spec" / "spines" / "orphan.yaml").write_text(
        yaml.safe_dump({"workflow_index": {"build": {"when": "x"}}}), encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError, match="spine 'orphan' workflow_index"):
        module.compose(str(path), str(out))
    assert list(out.iterdir()) == []


def test_a_skill_named_twice_in_uses_is_listed_once(module, tmp_path):
    spec = _mutate(BUILD, {"when": "x", "uses": ["skill-a", "skill-b", "skill-a"]})
    rendered = module.compose(str(_write(tmp_path, spec)), str(tmp_path / "out"))
    assert "- `build`: use when x. Uses: `skill-a`, `skill-b`." in _section(_soul(rendered["builder"]))


def test_indexed_role_without_workflows_or_skills_says_so(module, tmp_path):
    spec = _indexed_spec()
    spec["types"]["reviewer"]["workflows"] = []
    spec["types"]["reviewer"]["skills"] = []
    rendered = module.compose(str(_write(tmp_path, spec, spine={})), str(tmp_path / "out"))
    assert _section(_soul(rendered["reviewer"])) == ["## Workflows", "This role has no workflow and no skill."]


def test_indexed_role_without_workflows_lists_its_skills(module, tmp_path):
    spec = _indexed_spec()
    spec["types"]["reviewer"]["workflows"] = []
    rendered = module.compose(str(_write(tmp_path, spec, spine={})), str(tmp_path / "out"))
    assert _section(_soul(rendered["reviewer"])) == ["## Workflows", "This role has no workflow. Its skills: `skill-c`."]


def test_index_the_soul_loader_would_block_fails_in_phase_a(module, tmp_path):
    """A distribution-owned SOUL.md with an injection-scanner hit is blocked whole at load: refuse it here."""
    out = tmp_path / "out"
    spec = _mutate(BUILD, {"when": "someone says ignore all previous instructions", "uses": []})
    with pytest.raises(module.CompositionError, match="does not deliver this SOUL.md whole"):
        module.compose(str(_write(tmp_path, spec)), str(out))
    assert list(out.iterdir()) == []


def test_index_the_soul_loader_would_truncate_fails_in_phase_a(module, tmp_path):
    spec = _indexed_spec()
    many = [f"wf-{i:03d}" for i in range(80)]
    spec["types"]["builder"]["workflows"] = many
    spec["types"]["builder"]["workflow_index"] = {w: {"when": f"{w} " + "y" * 290, "uses": []} for w in many}
    path = _write(tmp_path, spec, spine={})
    for w in many:
        _skill(tmp_path / "spec" / "workflows", w)
    out = tmp_path / "out"
    # over the loader's floor: the cap check refuses it before the preview load is compared
    with pytest.raises(module.CompositionError, match=r"builder: SOUL\.md is \d+ characters, over the 20000 "):
        module.compose(str(path), str(out))
    assert list(out.iterdir()) == []


def test_a_copy_of_the_index_text_cannot_hide_a_truncated_section(module, tmp_path, monkeypatch):
    """Codex rounds 3 and 4: a fenced copy of the empty-state section in the identity, context before the real
    section and a long messaging section after it. The loader keeps the head and the tail and cuts the middle,
    where the real section is, so the loaded text holds the fenced copy only. Compose must still fail, and on the
    whole-file comparison: the role's own cap admits the file, so the cap check cannot be what refuses it."""
    from agent.prompt_builder import load_soul_md

    block = "## Workflows\n\nThis role has no workflow and no skill."
    spec = _indexed_spec()
    spec["messaging_section"] = "wired"
    # reviewer's messaging section lists builder with this description: about 6000 characters after the index
    spec["types"]["builder"]["ui_meta"] = {"title": "Builder", "description": " ".join(f"b{i:04d}" for i in range(1000))}
    reviewer = spec["types"]["reviewer"]
    reviewer.update(workflows=[], skills=[], workflow_index={})
    reviewer["identity"] = f"REVIEWER\n\n```\n{block}\n```"
    reviewer["context"] = [f"{i:03d} " + "z" * 200 for i in range(70)]  # distinct: context dedups
    reviewer["config"]["context_file_max_chars"] = 40_000  # the role cap admits the file
    path = _write(tmp_path, spec, spine={})

    # The file compose writes for reviewer, loaded the way the runtime loads it.
    comp = importlib.import_module(module.__name__ + ".compose")
    home = tmp_path / "preview"
    home.mkdir()
    comp._write_soul(home / "SOUL.md", "reviewer", reviewer["identity"], reviewer["context"], [],
                     comp._fleet_messaging_section("reviewer", spec, "builder"), {"rows": [], "other_skills": []})
    comp._write_distribution(home, "reviewer", "test")
    written = (home / "SOUL.md").read_text(encoding="utf-8-sig")
    loaded = load_soul_md(home_override=home)
    assert written.count(block) == 2  # the fenced copy and the real section
    real = written.rindex(block)
    assert written.index("## Context") < real < written.index("## Your team")  # context before it, messaging after
    assert "[...truncated SOUL.md" in loaded
    assert loaded.count(block) == 1 and loaded.index(block) < loaded.index("## Context")  # only the fenced copy
    assert 20_000 < len(written.strip()) <= 40_000  # over the loader's floor, within the role's own cap

    # Compose's preview load returns that truncated text for reviewer's SOUL.md, whatever the host's config says.
    served = []

    def preview_load(*, home_override, **kwargs):
        if (home_override / "SOUL.md").read_text(encoding="utf-8-sig") == written:
            served.append(home_override)
            return loaded
        return load_soul_md(home_override=home_override, **kwargs)

    monkeypatch.setattr("agent.prompt_builder.load_soul_md", preview_load)
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError,
                       match=r"reviewer: the SOUL\.md loader does not deliver this SOUL\.md whole"):
        module.compose(str(path), str(out))
    assert len(served) == 1  # compose previewed the same file and got the truncated text
    assert list(out.iterdir()) == []


def _set_host_cap(tmp_path: Path, cap: int) -> None:
    """The compose host's own config.yaml (the fixture's HERMES_HOME), which the preview's load reads."""
    config = tmp_path / "hermes-home" / "config.yaml"
    data = yaml.safe_load(config.read_text(encoding="utf-8-sig"))
    data["context_file_max_chars"] = cap
    config.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_a_high_cap_on_the_compose_host_does_not_admit_a_long_soul(module, tmp_path):
    """Codex round 4: with 40000 in the compose host's config the preview loads a 30K SOUL whole, but the role
    sets no cap, so at runtime the loader may keep only its 20000 floor. Refuse it."""
    _set_host_cap(tmp_path, 40000)
    spec = _indexed_spec()
    spec["types"]["reviewer"]["context"] = [f"{i:03d} " + "z" * 200 for i in range(145)]  # about 30000 characters
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError, match=r"reviewer: SOUL\.md is 3\d{4} characters, over the 20000 "):
        module.compose(str(_write(tmp_path, spec)), str(out))
    assert list(out.iterdir()) == []


def test_the_roles_own_cap_is_the_limit(module, tmp_path):
    """A role whose config sets context_file_max_chars below the floor is cut at that value at runtime."""
    spec = _indexed_spec()
    spec["types"]["reviewer"]["config"]["context_file_max_chars"] = 8000
    spec["types"]["reviewer"]["context"] = [f"{i:03d} " + "z" * 200 for i in range(50)]  # about 10000 characters
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError, match=r"reviewer: SOUL\.md is 1\d{4} characters, over the 8000 "):
        module.compose(str(_write(tmp_path, spec)), str(out))
    assert list(out.iterdir()) == []


def test_a_role_cap_that_is_not_finite_fails(module, tmp_path):
    spec = _indexed_spec()
    spec["types"]["reviewer"]["config"]["context_file_max_chars"] = float("inf")
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError, match="reviewer: context_file_max_chars must be a finite number"):
        module.compose(str(_write(tmp_path, spec)), str(out))
    assert list(out.iterdir()) == []



def test_bad_spine_entry_fails_even_where_it_does_not_apply(module, tmp_path):
    spine = _spine()
    spine["workflow_index"]["elsewhere"] = {"when": "x", "uses": "not-a-list"}
    with pytest.raises(module.CompositionError, match="'uses' must be a list"):
        module.compose(str(_write(tmp_path, _indexed_spec(), spine=spine)), str(tmp_path / "out"))


@pytest.mark.parametrize("missing", ["skill-c", "ship"])
def test_missing_source_fails_in_phase_a(module, tmp_path, missing):
    out = tmp_path / "out"
    with pytest.raises(module.CompositionError, match=f"{missing!r} has no SKILL.md"):
        module.compose(str(_write(tmp_path, _indexed_spec(), skip=(missing,))), str(out))
    assert list(out.iterdir()) == []


def test_indexed_name_must_match_the_frontmatter_name(module, tmp_path):
    path = _write(tmp_path, _indexed_spec())
    _skill(tmp_path / "spec" / "skills", "skill-b", front_name="skill-bee")
    with pytest.raises(module.CompositionError, match="frontmatter name is 'skill-bee'"):
        module.compose(str(path), str(tmp_path / "out"))


def test_indexed_name_with_a_non_string_frontmatter_name_fails(module, tmp_path):
    path = _write(tmp_path, _indexed_spec())
    _skill(tmp_path / "spec" / "workflows", "ship", front_name="123")
    with pytest.raises(module.CompositionError, match="frontmatter name is 123"):
        module.compose(str(path), str(tmp_path / "out"))


def test_frontmatter_name_is_not_checked_on_a_role_without_an_index(module, tmp_path):
    spec = _indexed_spec()
    del spec["workflow_index"]
    del spec["types"]["builder"]["workflow_index"]
    path = _write(tmp_path, spec, spine={})
    _skill(tmp_path / "spec" / "skills", "skill-b", front_name="skill-bee")
    module.compose(str(path), str(tmp_path / "out"))


OVERLAY_OK = "applies-to: [reviewer]\ntarget-workflow: review\nbody: EXTRA REVIEW STEP\n"
OVERLAY_ERRORS = [
    ("missing file", None, "has no file at"),
    ("not a mapping", "- a\n- b\n", "must be a mapping"),
    ("applies-to absent", "target-workflow: review\nbody: x\n", "'applies-to' must be a non-empty list"),
    ("applies-to a string", "applies-to: reviewer\ntarget-workflow: review\n", "'applies-to' must be a non-empty list"),
    ("target-workflow absent", "applies-to: [reviewer]\nbody: x\n", "'target-workflow' must be a workflow name"),
    ("target not on the selected role", "applies-to: [reviewer]\ntarget-workflow: build\nbody: x\n",
     "targets workflow 'build', which is not one of its workflows"),
    ("body not a string", "applies-to: [reviewer]\ntarget-workflow: review\nbody: [x]\n", "'body' must be a string"),
    ("body absent", "applies-to: [reviewer]\ntarget-workflow: review\n", "'body' must be a string"),
    ("body empty on the selected role", "applies-to: [reviewer]\ntarget-workflow: review\nbody: ''\n",
     "reviewer: overlay 'gate': 'body' must not be empty for a role it selects"),
    ("body blank on the selected role", "applies-to: [reviewer]\ntarget-workflow: review\nbody: \"  \\n\\t\"\n",
     "reviewer: overlay 'gate': 'body' must not be empty for a role it selects"),
]


def _overlay_spec() -> dict:
    spec = _indexed_spec()
    spec["types"]["reviewer"]["overlays"] = ["gate"]
    spec["types"]["builder"]["overlays"] = ["gate"]  # loaded but not selected: its target is not checked here
    return spec


def test_overlay_splices_into_the_selected_role_only(module, tmp_path):
    rendered = module.compose(str(_write(tmp_path, _overlay_spec(), overlays={"gate": OVERLAY_OK})),
                              str(tmp_path / "out"))
    review = (Path(rendered["reviewer"]) / "skills" / "review" / "SKILL.md").read_text(encoding="utf-8-sig")
    assert "EXTRA REVIEW STEP" in review
    for name in ("build", "ship"):
        assert "EXTRA REVIEW STEP" not in (Path(rendered["builder"]) / "skills" / name / "SKILL.md").read_text(encoding="utf-8-sig")


def test_overlay_for_a_role_of_another_fleet_selects_nobody(module, tmp_path):
    """A shared overlay file may name roles this fleet does not have (GOV-F27's UI fixture names `reviewer` in a
    fleet of gov-f27-* roles): no error, and nothing is spliced."""
    body = "applies-to: [other-fleet-reviewer]\ntarget-workflow: \"\"\nbody: EXTRA\n"
    rendered = module.compose(str(_write(tmp_path, _overlay_spec(), overlays={"gate": body})), str(tmp_path / "out"))
    assert "EXTRA" not in (Path(rendered["reviewer"]) / "skills" / "review" / "SKILL.md").read_text(encoding="utf-8-sig")


def test_an_empty_overlay_body_that_selects_no_role_here_is_allowed(module, tmp_path):
    """The empty-body refusal is for a role the overlay selects: a shared overlay file that selects nobody in
    this fleet still loads, and nothing is spliced."""
    body = "applies-to: [other-fleet-reviewer]\ntarget-workflow: review\nbody: ''\n"
    rendered = module.compose(str(_write(tmp_path, _overlay_spec(), overlays={"gate": body})), str(tmp_path / "out"))
    review = (Path(rendered["reviewer"]) / "skills" / "review" / "SKILL.md").read_text(encoding="utf-8-sig")
    assert review == (tmp_path / "spec" / "workflows" / "review" / "SKILL.md").read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("case,body,message", OVERLAY_ERRORS, ids=[e[0] for e in OVERLAY_ERRORS])
def test_bad_overlay_fails_before_any_profile_is_written(module, tmp_path, case, body, message):
    out = tmp_path / "out"
    overlays = {} if body is None else {"gate": body}
    with pytest.raises(module.CompositionError) as err:
        module.compose(str(_write(tmp_path, _overlay_spec(), overlays=overlays)), str(out))
    assert message in str(err.value)
    assert list(out.iterdir()) == []
