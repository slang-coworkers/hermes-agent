"""GOV-F23 deny floor: the ONE tag push it lets through is a create of a single Slang release tag at a commit id.

`git push <remote> <commit>:refs/tags/vYYYY.N[.N]` passes; a tag with any other name, a delete (any spelling), a bulk
tag push, a force / +refspec overwrite and a local `git tag` are refused by the floor on every rendered profile. The
floor is uniform for every role: who may create the tag, and in which repository, is the deployment's rule, not the
floor's.

The floor is read through the real matcher (tools/approval_floors._match_user_deny_rule: case-folded fnmatch over the
same command variants the guard uses), with approvals.deny set to the render's _GOV_APPROVALS_DENY_FLOOR.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

from tools import approval_context
from tools import approval_floors

ROOT = Path(__file__).resolve().parents[2]
RELEASE = re.compile(r"v20[2-9][0-9]\.(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2}))?")  # the release-name pattern
SHA = "0123456789abcdef0123456789abcdef01234567"


def _floor() -> list[str]:
    path = ROOT / "plugins" / "nv-coworker-compose" / "compose.py"
    spec = importlib.util.spec_from_file_location("_gov_f23_tag_floor_compose", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)
    return list(mod._GOV_APPROVALS_DENY_FLOOR)


FLOOR = _floor()


@pytest.fixture()
def deny(monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"deny": FLOOR})
    return approval_floors._match_user_deny_rule


# ------------------------------------------------------------------------------------------- the one allowed push
@pytest.mark.parametrize("cmd", [
    f"git push origin {SHA}:refs/tags/v2026.23.1",
    f"git push gitlab {SHA}:refs/tags/v2026.23",
    f"git push origin {SHA}:refs/tags/v2026.0",
    f"git push origin {SHA}:refs/tags/v2026.123.45",
    f"git -C /tmp/slang push origin {SHA}:refs/tags/v2026.23.0",
    f"cd /tmp/slang && git push origin {SHA}:refs/tags/v2026.24",
    "git push origin HEAD:refs/tags/v2026.25",  # the floor checks the name; any commit-ish source
])
def test_the_release_tag_create_passes(deny, cmd):
    assert deny(cmd) is None, cmd


# ------------------------------------------------------------------------------------------- still refused
@pytest.mark.parametrize("cmd", [
    # another name
    f"git push origin {SHA}:refs/tags/v2026.23.1-test",
    f"git push origin {SHA}:refs/tags/v2026.12.0.1",
    f"git push origin {SHA}:refs/tags/vulkan-sdk-1.4.350.1",
    f"git push origin {SHA}:refs/tags/before-rebase-2026.12.11",
    f"git push origin {SHA}:refs/tags/latest",
    f"git push origin {SHA}:refs/tags/v2026",
    f"git push origin {SHA}:refs/tags/v2026.023",
    f"git -C /w push origin {SHA}:refs/tags/coworker-rebase/20261211-01",
    "git push origin 'refs/tags/*:refs/tags/*'",
    # a delete, any spelling
    "git push origin :refs/tags/v2026.23.1",
    "git push origin ':refs/tags/v2026.23.1'",
    'git push origin ":refs/tags/v2026.23.1"',
    "git push origin :v2026.23.1",
    "git push origin --delete v2026.23.1",
    "git push --delete origin refs/tags/v2026.23.1",
    "git push origin -d v2026.23.1",
    "git push -d origin v2026.23.1",
    "git -C /w push origin --delete tag v2026.23.1",
    "git push --del origin v2026.1",              # an abbreviation git accepts
    "git push --dele origin v2026.1",
    # an overwrite / move
    f"git push --force origin {SHA}:refs/tags/v2026.23.1",
    f"git push -f origin {SHA}:refs/tags/v2026.23.1",
    f"git push origin +{SHA}:refs/tags/v2026.23.1",
    f"git push origin '+{SHA}:refs/tags/v2026.23.1'",
    f"git push --force-with-lease origin {SHA}:refs/tags/v2026.23.1",
    "git tag -f v2026.23.1 HEAD",
    f"git tag v2026.23.1 {SHA}",
    # a bulk push
    "git push --tags origin",
    "git push origin --tags",
    "git push --follow-tags origin HEAD:refs/heads/bot/x",
    "git push --mirror origin",
    "git push --mir origin",
    "git push --tag origin",
    "git push origin --tags --porcelain",
    "git push --follow origin HEAD:refs/heads/bot/x",
    "git push --prune origin 'refs/heads/*:refs/heads/*'",
    "git push --pru origin 'refs/heads/*:refs/heads/*'",
    "git -c push.followTags=true push origin HEAD:refs/heads/bot/x",
    "git config push.followTags true",
    "git config remote.origin.mirror true",
    "git remote add --mirror=push backup https://example.invalid/x.git",
    "git config remote.origin.push 'refs/tags/*:refs/tags/*'",
    f"git push origin {SHA}:refs/tags/v2026.23.1 HEAD:refs/heads/bot/x",  # a release tag with a branch beside it
    # a push refspec given inline as a git global option: it sits before the `push` verb (codex round 1 on 73f090c)
    "git -c remote.origin.push=+HEAD:refs/tags/v2026.23.1 push origin",
    "git -c remote.origin.push=refs/tags/*:refs/tags/* push origin",
    "git -c 'remote.origin.push=+HEAD:refs/tags/v2026.23.1' push origin",
    "git -C /w -c remote.gitlab.push=HEAD:refs/tags/latest push gitlab",
    "git -c Remote.Origin.Push=+HEAD:refs/tags/v2026.1 push origin",
    "git --config-env=remote.origin.push=REFSPEC push origin",
])
def test_every_other_tag_push_is_refused(deny, cmd):
    assert deny(cmd) is not None, cmd


@pytest.mark.parametrize("cmd", [
    "git push origin main", "git push -u origin fix", "git push -u origin dev", "git push origin HEAD:refs/heads/bot/x",
    "git push origin HEAD:refs/heads/fix-ad", "git push origin bot/delete-old", "git push --dry-run origin main",
    "git push -n origin main", "git -C /tmp/repo push -u origin fix", "git fetch --tags origin", "git fetch origin --prune",
    "git ls-remote origin 'refs/tags/*'", "git fetch origin refs/tags/latest:refs/tags/latest",
    "git rev-parse refs/tags/v2026.23.1^{}", "git describe --tags --match 'v20[2-9][0-9].[0-9]*'",
    "git commit -m 'push +1'", "git commit -m 'add tag support'",
    # over-block regressions: a path with `push` in it, `--tags` inside a branch name, refs/tags/ inside a branch name,
    # and the gh/glab flags a chained `git push ... && glab ...` carries
    "git -C /tmp/push-tools fetch origin refs/tags/latest:refs/tags/latest",
    "git push origin HEAD:refs/heads/ci--tags",
    "git push origin HEAD:refs/heads/archive/refs/tags/latest",
    "git push origin HEAD:refs/heads/bot/x && glab mr create --target-branch main --description 'Fix' --milestone m1",
    "git push -u origin bot/x && gh pr create --draft --title 'v2026 fix' --body 'done :tada:'",
    "git push -u origin bot/x && gh pr create -d -t 'fix' -b 'body'",
    "git push origin HEAD:refs/heads/bot/x && glab release create --tag-name x",
    "git -c remote.origin.pushurl=https://example.invalid/x.git push origin HEAD:refs/heads/bot/x",
    "git -c http.extraheader=x push origin HEAD:refs/heads/bot/x",
])
def test_ordinary_git_is_not_over_blocked(deny, cmd):
    assert deny(cmd) is None, cmd


def _names():
    parts = ["0", "1", "9", "00", "01", "10", "99", "100", "999", "1000", "023", "", "a", "1a", "-", "x1"]
    out = set()
    for y in ("v2026", "v2019", "v2030", "v2099", "v1999", "v20", "v202", "v20260", "x2026", "2026", "v", "", "v2"):
        out.add(y)
        for a in parts:
            out.add(f"{y}.{a}")
            for b in parts:
                out.add(f"{y}.{a}.{b}")
                out.update(f"{y}.{a}.{b}.{c}" for c in ("1", "", "0", "01"))
    return sorted(out)


def test_the_floor_refuses_exactly_the_non_release_names(deny):
    """Over ~20k short name shapes: the floor refuses `git push origin <sha>:refs/tags/<name>` iff the name is not a
    release name. (Case-folding is the one gap: `V2026.1` passes the floor; the case-sensitive RELEASE regex refuses it.)"""
    wrong = [n for n in _names() if (deny(f"git push origin {SHA}:refs/tags/{n}") is None) != bool(RELEASE.fullmatch(n))]
    assert wrong == [], wrong[:20]
    assert deny(f"git push origin {SHA}:refs/tags/V2026.1") is None and not RELEASE.fullmatch("V2026.1")
