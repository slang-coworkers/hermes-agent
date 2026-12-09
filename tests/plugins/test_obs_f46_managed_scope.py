"""Managed-scope policy for OBS-F46's active-.env capture writer.

The ADR scopes the managed-scope behavior of ``apply_capture_env`` as a
code-review checkpoint rather than part of the three hermetic acceptance
criteria, so these live beside — not inside — the AC test and are NOT
``test_ac_obs_f46_*`` (they mint no acceptance-criterion id). They prove the
write-time policy contract: enabling capture (the operator's explicit opt-in) in a
coworker's active ``.env`` must never silently override machine-global managed
policy; the default (capture OFF) writes nothing new and consults no policy.

- A managed scope that already provides a truthy ``HERMES_DUMP_REQUESTS`` is a
  no-op success (the machine already enabled it; do not fight it).
- A managed scope that pins the key falsy, or a package-managed install that owns
  the environment, is an explicit operator action — surfaced as an error, never a
  silent local override.

The plugin is loaded through the real discovery path (as the AC test does) so the
behavior under test is the one that actually registers.
"""

from pathlib import Path
import errno
import os
import shutil

import pytest
import hermes_yaml as yaml

from hermes_cli import managed_scope
from hermes_cli.plugins import PluginManager

PLUGIN_KEY = "nv-coworker-compose"
REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SRC = REPO_ROOT / "plugins" / PLUGIN_KEY

CAPTURE_KEY = "HERMES_DUMP_REQUESTS"


def _load(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    plugins_dir = home / "plugins"
    plugins_dir.mkdir(parents=True)
    shutil.copytree(PLUGIN_SRC, plugins_dir / PLUGIN_KEY)
    (home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": [PLUGIN_KEY]}}),
        encoding="utf-8",
    )
    empty_bundled = tmp_path / "bundled-plugins"
    empty_bundled.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(empty_bundled))
    manager = PluginManager()
    manager.discover_and_load()
    loaded = manager._plugins[PLUGIN_KEY]
    assert loaded.enabled is True and loaded.error is None and loaded.module is not None
    return loaded.module


def _managed_dir_with(tmp_path, monkeypatch, env_body):
    """Point HERMES_MANAGED_DIR at a tmp managed scope carrying *env_body*.

    HERMES_MANAGED_DIR is honored even under pytest (managed_scope.get_managed_dir
    resolves the override before the pytest guard), so this exercises the real
    managed-scope reader.
    """
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_text(env_body, encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()
    return managed


@pytest.mark.parametrize("truthy", ["true", "yes"])
def test_managed_truthy_is_noop_success(tmp_path, monkeypatch, truthy):
    module = _load(tmp_path, monkeypatch)
    _managed_dir_with(tmp_path, monkeypatch, f"{CAPTURE_KEY}={truthy}\n")

    profile = tmp_path / "prof"
    profile.mkdir()
    module.apply_capture_env(str(profile), enable=True)

    # Managed scope already enabled it machine-wide: no profile write at all.
    assert not (profile / ".env").exists()


def test_managed_falsy_raises_and_leaves_target_untouched(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    _managed_dir_with(tmp_path, monkeypatch, f"{CAPTURE_KEY}=false\n")

    profile = tmp_path / "prof"
    profile.mkdir()
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)

    # A managed falsy pin is an administrative decision: no silent local override.
    assert not (profile / ".env").exists()


def test_managed_policy_read_failure_raises_and_leaves_target_untouched(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    # Invalid UTF-8 in the managed .env: read_text(encoding="utf-8") raises
    # UnicodeDecodeError, which managed_scope.load_managed_env swallows to {}
    # (fail-open). apply_capture_env must fail CLOSED rather than write the profile.
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_bytes(b"\xff\xfe " + CAPTURE_KEY.encode() + b"=true\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()

    profile = tmp_path / "prof"
    profile.mkdir()
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)
    assert not (profile / ".env").exists()


def test_package_managed_install_raises_and_leaves_target_untouched(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    # No managed .env carries the key, but the install is package-managed.
    managed_scope.invalidate_managed_cache()
    monkeypatch.setenv("HERMES_MANAGED", "nixos")

    profile = tmp_path / "prof"
    profile.mkdir()
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)

    assert not (profile / ".env").exists()


def test_opt_in_refusal_never_echoes_the_managed_value(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    sentinel = "sk-SENTINEL-not-a-real-credential-0123456789"
    _managed_dir_with(tmp_path, monkeypatch, f"{CAPTURE_KEY}={sentinel}\n")
    profile = tmp_path / "prof"
    profile.mkdir()
    with pytest.raises(module.CaptureEnvManagedError) as err:
        module.apply_capture_env(str(profile), enable=True)
    assert sentinel not in str(err.value)
    assert not (profile / ".env").exists()


# ---- the default: capture OFF, nothing new written, no policy consulted ----------------------


@pytest.mark.parametrize("managed_body", [
    f"{CAPTURE_KEY}=false\n", f"{CAPTURE_KEY}=true\n", f"{CAPTURE_KEY}=${{CAPTURE_ADMIN:-true}}\n", None,
])
def test_default_writes_nothing_whatever_the_managed_scope(tmp_path, monkeypatch, managed_body):
    module = _load(tmp_path, monkeypatch)
    if managed_body is not None:
        _managed_dir_with(tmp_path, monkeypatch, managed_body)
    monkeypatch.setenv("HERMES_MANAGED", "nixos")  # not consulted: nothing is enabled
    profile = tmp_path / "prof"
    profile.mkdir()
    module.capture_preflight(str(profile))
    module.apply_capture_env(str(profile))
    assert not (profile / ".env").exists()
    (profile / ".env").write_text("KEEP=1\n", encoding="utf-8")
    module.apply_capture_env(str(profile))
    assert (profile / ".env").read_text(encoding="utf-8") == "KEEP=1\n"


def test_default_removes_the_line_earlier_installers_wrote(tmp_path, monkeypatch):
    """Earlier versions appended exactly `HERMES_DUMP_REQUESTS=true`: the default removes every
    such line, keeping all other lines byte for byte (CRLF too) and the file mode."""
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(f"A=1\r\n{CAPTURE_KEY}=true\r\nB=2\r\n{CAPTURE_KEY}=true".encode())
    env.chmod(0o640)
    module.capture_preflight(str(profile))
    assert env.read_bytes() == b"A=1\r\nB=2\r\n"
    assert (env.stat().st_mode & 0o777) == 0o640
    module.apply_capture_env(str(profile))  # nothing left to remove: no write
    assert env.read_bytes() == b"A=1\r\nB=2\r\n"


@pytest.mark.parametrize("line", [
    f"{CAPTURE_KEY}=1", f"export {CAPTURE_KEY}=true", f"{CAPTURE_KEY}=true # debugging",
    f"  {CAPTURE_KEY}=true", f"{CAPTURE_KEY}=false",
])
def test_default_leaves_a_deliberate_operator_value_untouched(tmp_path, monkeypatch, line):
    """Any other form is not what an earlier installer wrote: it is the operator's explicit choice."""
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    body = f"{line}\nKEEP=1\n"
    (profile / ".env").write_text(body, encoding="utf-8")
    module.apply_capture_env(str(profile))
    assert (profile / ".env").read_text(encoding="utf-8") == body


def test_default_cleans_the_way_the_loader_decodes(tmp_path, monkeypatch):
    """UTF-16 (BOM) and latin-1 files are decoded as the loader decodes them: the legacy line
    goes, every other byte (encoding, BOM) stays."""
    import codecs

    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(codecs.BOM_UTF16_LE + f"A=1\n{CAPTURE_KEY}=true\n".encode("utf-16-le"))
    module.apply_capture_env(str(profile))
    assert env.read_bytes() == codecs.BOM_UTF16_LE + "A=1\n".encode("utf-16-le")

    env.write_bytes(b"# caf\xe9 notes\n" + f"{CAPTURE_KEY}=true\n".encode() + b"B=\xe9\n")
    module.apply_capture_env(str(profile))
    assert env.read_bytes() == b"# caf\xe9 notes\nB=\xe9\n"


def test_default_cleanup_turns_capture_off_for_the_shipped_loader(tmp_path, monkeypatch):
    """Checked against the loader this release ships (``load_hermes_dotenv``: its sanitizer, then its
    dotenv parser), not against bytes only. For every encoding and line ending a legacy line can sit
    in, an untouched copy of the file turns capture ON at load, and after the default install's
    cleanup the same file loads with capture OFF and its other keys still set."""
    import codecs

    from hermes_cli.env_loader import load_hermes_dotenv

    module = _load(tmp_path, monkeypatch)
    legacy = f"{CAPTURE_KEY}=true"
    bodies = {
        "utf-8": f"KEEP_A=1\n{legacy}\n".encode(),
        "utf-8 bom crlf": codecs.BOM_UTF8 + f"KEEP_A=1\r\n{legacy}\r\n".encode(),
        "utf-8 no final newline": f"KEEP_A=1\n{legacy}".encode(),
        "utf-16 le bom": codecs.BOM_UTF16_LE + f"KEEP_A=1\n{legacy}\n".encode("utf-16-le"),
        # No BOM: the loader reads NUL-padded text and strips the NULs before it parses.
        "utf-16 le no bom": f"KEEP_A=1\n{legacy}\n".encode("utf-16-le"),
        "latin-1": b"# caf\xe9\nKEEP_A=1\n" + legacy.encode() + b"\n",
    }
    monkeypatch.delenv(CAPTURE_KEY, raising=False)
    monkeypatch.delenv("KEEP_A", raising=False)

    def loaded(home):
        os.environ.pop(CAPTURE_KEY, None)
        os.environ.pop("KEEP_A", None)
        monkeypatch.setenv("HERMES_HOME", str(home))
        load_hermes_dotenv(hermes_home=str(home), load_external_secrets=False)
        return os.environ.get(CAPTURE_KEY), os.environ.get("KEEP_A")

    try:
        for label, body in bodies.items():
            untouched = tmp_path / f"untouched-{label}"
            cleaned = tmp_path / f"cleaned-{label}"
            for home in (untouched, cleaned):
                home.mkdir()
                (home / ".env").write_bytes(body)
            assert loaded(untouched) == ("true", "1"), f"{label}: the legacy line must be live before cleanup"
            module.capture_preflight(str(cleaned))
            assert loaded(cleaned) == (None, "1"), f"{label}: capture must load OFF after cleanup"
    finally:
        os.environ.pop(CAPTURE_KEY, None)
        os.environ.pop("KEEP_A", None)


def test_default_removes_only_top_level_legacy_bindings(tmp_path, monkeypatch):
    """A lookalike line inside a quoted multi-line value is data and stays; the BOM and CRLF stay."""
    import codecs

    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    body = f'Q="x\n{CAPTURE_KEY}=true\ny"\r\n{CAPTURE_KEY}=true\r\nB=2\r\n'
    env.write_bytes(codecs.BOM_UTF8 + body.encode("utf-8"))
    module.apply_capture_env(str(profile))
    assert env.read_bytes() == codecs.BOM_UTF8 + f'Q="x\n{CAPTURE_KEY}=true\ny"\r\nB=2\r\n'.encode()


def test_default_leaves_a_symlink_alone_and_refuses_a_hard_link_holding_the_line(tmp_path, monkeypatch):
    """A symlinked .env (e.g. an alias of the managed or launch .env) belongs to another scope and is
    never rewritten. A hard link is never rewritten either (that would split the link), but it can
    be the installer's own old file linked elsewhere (a backup): if it still holds the line, the
    default refuses, so capture never stays on silently. Without the line it is left alone."""
    module = _load(tmp_path, monkeypatch)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    target = secrets / "shared.env"
    body = f"TOKEN_REF=x\n{CAPTURE_KEY}=true\n"
    target.write_text(body, encoding="utf-8")
    profile = tmp_path / "prof"
    profile.mkdir()
    (profile / ".env").symlink_to(target)
    module.apply_capture_env(str(profile))
    assert (profile / ".env").is_symlink()
    assert target.read_text(encoding="utf-8") == body

    (profile / ".env").unlink()
    os.link(target, profile / ".env")
    with pytest.raises(module.CaptureEnvManagedError, match="hard-linked"):
        module.capture_preflight(str(profile))
    assert target.read_text(encoding="utf-8") == body and os.stat(profile / ".env").st_nlink == 2

    target.write_text("TOKEN_REF=x\n", encoding="utf-8")
    module.capture_preflight(str(profile))
    assert target.read_text(encoding="utf-8") == "TOKEN_REF=x\n" and os.stat(profile / ".env").st_nlink == 2


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
def test_default_keeps_blank_lines_before_the_legacy_line(tmp_path, monkeypatch, nl):
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(f"A=1{nl}{nl}{CAPTURE_KEY}=true{nl}{nl}B=2{nl}".encode())
    module.apply_capture_env(str(profile))
    assert env.read_bytes() == f"A=1{nl}{nl}{nl}B=2{nl}".encode()


def test_default_clears_an_inherited_default_acl(tmp_path, monkeypatch):
    """A directory default ACL must not reach the rewritten .env when the original had none."""
    import shutil as _shutil
    import subprocess

    if not hasattr(os, "getxattr") or not _shutil.which("setfacl"):
        pytest.skip("no POSIX ACL tooling here")
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_text(f"{CAPTURE_KEY}=true\n", encoding="utf-8")
    env.chmod(0o600)
    if subprocess.run(["setfacl", "-d", "-m", "u:nobody:rw", str(profile)], capture_output=True,
                      check=False).returncode != 0:
        pytest.skip("this filesystem does not take default ACLs")
    try:
        os.getxattr(env, "system.posix_acl_access")
        pytest.skip("the original already has an ACL")
    except OSError:
        pass
    module.apply_capture_env(str(profile))
    with pytest.raises(OSError):
        os.getxattr(env, "system.posix_acl_access")
    assert (env.stat().st_mode & 0o777) == 0o600 and env.read_text(encoding="utf-8") == ""


def test_default_rewrite_carries_the_posix_acl(tmp_path, monkeypatch):
    """The replacement file gets the original's POSIX ACL (and mode, owner) before it replaces it."""
    if not hasattr(os, "getxattr"):
        pytest.skip("no xattr API on this platform")
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_text(f"{CAPTURE_KEY}=true\n", encoding="utf-8")
    copied = []
    monkeypatch.setattr(os, "getxattr", lambda path, name: b"ACL-BYTES" if name == "system.posix_acl_access" else b"")
    monkeypatch.setattr(os, "setxattr", lambda path, name, value: copied.append((str(path), name, value)))
    module.apply_capture_env(str(profile))
    assert [(n, v) for _p, n, v in copied] == [("system.posix_acl_access", b"ACL-BYTES")]
    assert copied[0][0] != str(env)  # set on the staged file, before the replace
    assert env.read_text(encoding="utf-8") == ""


def test_default_refuses_when_the_legacy_line_cannot_be_removed(tmp_path, monkeypatch):
    """Capture would stay ON: an explicit operator action, raised before anything is installed."""
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    body = f"{CAPTURE_KEY}=true\n"
    (profile / ".env").write_text(body, encoding="utf-8")

    def busy(*_a, **_k):  # the publish fails (a bind-mounted .env answers EBUSY); root or not
        raise OSError(errno.EBUSY, "Device or resource busy")
    monkeypatch.setattr(module, "_atomic_rewrite_preserving", busy)
    with pytest.raises(module.CaptureEnvManagedError) as refused:
        module.capture_preflight(str(profile))
    assert (profile / ".env").read_text(encoding="utf-8") == body
    # The line is still there, so capture is ON: the message must not say it stays off.
    assert "stays off" not in str(refused.value) and "capture is on" in str(refused.value)


def test_opt_in_reads_the_managed_file_like_startup(tmp_path, monkeypatch):
    """A managed `'KEY'=false` (quoted key, as startup parses it) is a falsy pin: the opt-in
    refuses and writes nothing."""
    module = _load(tmp_path, monkeypatch)
    _managed_dir_with(tmp_path, monkeypatch, f"'{CAPTURE_KEY}'=false\n")
    profile = tmp_path / "prof"
    profile.mkdir()
    with pytest.raises(module.CaptureEnvManagedError):
        module.capture_preflight(str(profile), enable=True)
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)
    assert not (profile / ".env").exists()


def test_opt_in_keeps_quoted_multiline_values_and_drops_whole_capture_bindings(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    prompt = f'SYSTEM_PROMPT="line one\n{CAPTURE_KEY}=true\nline three"\n'
    env.write_text(prompt + f'{CAPTURE_KEY}="false\ncontinued"\nB=2\n', encoding="utf-8")
    module.apply_capture_env(str(profile), enable=True)
    assert env.read_text(encoding="utf-8") == prompt + f"B=2\n{CAPTURE_KEY}=true\n"



# ---- review round 1 (v0.23.6): managed reads like startup, target-home markers, the core .env lock,
# ---- byte-preserving opt-in ------------------------------------------------------------------------

def test_opt_in_reads_the_managed_file_after_startups_sanitizer(tmp_path, monkeypatch):
    """Startup sanitizes the managed .env (NULs stripped, UTF-16 decoded) before it parses it: a
    falsy pin it would apply refuses the opt-in, a statement the parser cannot parse (an
    unterminated quote) refuses it too, and a latin-1 managed file that pins nothing is readable
    policy, not a refusal."""
    import codecs

    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    managed = _managed_dir_with(tmp_path, monkeypatch, "")
    for body in (b"HERMES_DUMP_\x00REQUESTS=false\n",
                 codecs.BOM_UTF16_LE + f"{CAPTURE_KEY}=false\n".encode("utf-16-le"),
                 f'OTHER=1\n{CAPTURE_KEY}="false\n'.encode()):
        (managed / ".env").write_bytes(body)
        managed_scope.invalidate_managed_cache()
        with pytest.raises(module.CaptureEnvManagedError):
            module.capture_preflight(str(profile), enable=True)
        assert not (profile / ".env").exists()
    (managed / ".env").write_bytes(b"# caf\xe9\nOTHER=1\n")
    managed_scope.invalidate_managed_cache()
    module.apply_capture_env(str(profile), enable=True)
    assert (profile / ".env").read_text(encoding="utf-8") == f"{CAPTURE_KEY}=true\n"


def test_opt_in_refuses_a_package_managed_target_home(tmp_path, monkeypatch):
    """A .managed marker in the target profile home refuses the opt-in even when onboarding runs
    from an unmanaged home."""
    module = _load(tmp_path, monkeypatch)
    monkeypatch.delenv("HERMES_MANAGED", raising=False)
    profile = tmp_path / "prof"
    profile.mkdir()
    (profile / ".managed").write_text("nixos\n", encoding="utf-8")
    with pytest.raises(module.CaptureEnvManagedError):
        module.capture_preflight(str(profile), enable=True)
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)
    assert not (profile / ".env").exists()


def _save_during_lock(monkeypatch, env, line):
    """Stand in for core's .env write lock: a core writer that saved just before this rewrite got
    the lock adds *line*; the rewrite must read the file again inside the lock and keep it."""
    import contextlib

    from hermes_cli import config

    entered = []

    @contextlib.contextmanager
    def lock(path):
        assert Path(path) == env
        with open(env, "ab") as handle:
            handle.write(line)
        entered.append(path)
        yield

    monkeypatch.setattr(config, "_env_write_lock", lock)
    return entered


def test_default_cleanup_rewrites_under_the_core_env_lock(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(f"A=1\n{CAPTURE_KEY}=true\n".encode())
    entered = _save_during_lock(monkeypatch, env, b"NEW_TOKEN_REF=x\n")
    module.capture_preflight(str(profile))
    assert entered
    assert env.read_bytes() == b"A=1\nNEW_TOKEN_REF=x\n"


def test_default_cleanup_takes_no_lock_when_nothing_to_remove(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(b"A=1\n")
    entered = _save_during_lock(monkeypatch, env, b"X=1\n")
    module.capture_preflight(str(profile))
    assert not entered and env.read_bytes() == b"A=1\n"
    assert sorted(p.name for p in profile.iterdir()) == [".env"]


def test_opt_in_writes_under_the_core_env_lock(tmp_path, monkeypatch):
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(b"A=1\n")
    entered = _save_during_lock(monkeypatch, env, b"NEW_TOKEN_REF=x\n")
    module.apply_capture_env(str(profile), enable=True)
    assert entered
    assert env.read_bytes() == f"A=1\nNEW_TOKEN_REF=x\n{CAPTURE_KEY}=true\n".encode()


def test_default_cleanup_of_a_deleted_named_profile(tmp_path, monkeypatch):
    """Re-onboarding a deleted (tombstoned) named profile: core's .env lock refuses such a home, and
    no core writer writes there, so the cleanup runs without it instead of refusing the install."""
    from hermes_cli.config import _env_write_lock
    from hermes_cli.profiles import get_profile_dir
    from hermes_constants import mark_named_profile_deleted

    module = _load(tmp_path, monkeypatch)
    home = Path(get_profile_dir("obsdeleted"))
    home.mkdir(parents=True)
    env = home / ".env"
    env.write_bytes(f"A=1\n{CAPTURE_KEY}=true\n".encode())
    mark_named_profile_deleted(home)
    with pytest.raises(FileNotFoundError):
        with _env_write_lock(env):
            pass
    module.capture_preflight(str(home))
    assert env.read_bytes() == b"A=1\n"


def test_opt_in_keeps_bom_crlf_and_quoted_values_byte_for_byte(tmp_path, monkeypatch):
    import codecs

    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    body = f'A=1\r\nPROMPT="one\r\ntwo"\r\n{CAPTURE_KEY}=false\r\nB=2\r\n'
    env.write_bytes(codecs.BOM_UTF8 + body.encode())
    module.apply_capture_env(str(profile), enable=True)
    expected = codecs.BOM_UTF8 + f'A=1\r\nPROMPT="one\r\ntwo"\r\nB=2\r\n{CAPTURE_KEY}=true\r\n'.encode()
    assert env.read_bytes() == expected
    module.apply_capture_env(str(profile), enable=True)
    assert env.read_bytes() == expected, "a second opt-in is byte-for-byte stable"


def test_opt_in_writes_utf16_and_latin1_files_in_their_encoding(tmp_path, monkeypatch):
    """The opt-in accepts every encoding the loader loads, writes the file back in it, and the
    shipped loader then turns capture ON. A file the loader never loads (UTF-32) is refused."""
    import codecs

    from hermes_cli.env_loader import load_hermes_dotenv

    module = _load(tmp_path, monkeypatch)
    cases = {
        "utf16": (codecs.BOM_UTF16_LE + f"A=1\n{CAPTURE_KEY}=false\n".encode("utf-16-le"),
                  codecs.BOM_UTF16_LE + f"A=1\n{CAPTURE_KEY}=true\n".encode("utf-16-le")),
        "latin1": (b"# caf\xe9\nA=1\n", b"# caf\xe9\nA=1\n" + f"{CAPTURE_KEY}=true\n".encode()),
    }
    monkeypatch.delenv(CAPTURE_KEY, raising=False)
    try:
        for label, (before, after) in cases.items():
            profile = tmp_path / f"prof-{label}"
            profile.mkdir()
            (profile / ".env").write_bytes(before)
            module.apply_capture_env(str(profile), enable=True)
            assert (profile / ".env").read_bytes() == after, label
            os.environ.pop(CAPTURE_KEY, None)
            monkeypatch.setenv("HERMES_HOME", str(profile))
            load_hermes_dotenv(hermes_home=str(profile), load_external_secrets=False)
            assert os.environ.get(CAPTURE_KEY) == "true", label
    finally:
        os.environ.pop(CAPTURE_KEY, None)
    profile = tmp_path / "prof-utf32"
    profile.mkdir()
    body = codecs.BOM_UTF32_LE + "A=1\n".encode("utf-32-le")
    (profile / ".env").write_bytes(body)
    with pytest.raises(module.CaptureEnvManagedError):
        module.capture_preflight(str(profile), enable=True)
    assert (profile / ".env").read_bytes() == body


# ---- review round 2 (v0.23.6): the NUL-stripped parse, one managed read inside the lock, hard links,
# ---- an honest write-failure message --------------------------------------------------------------

def test_capture_bindings_are_found_in_the_text_the_loader_parses(tmp_path, monkeypatch):
    """The loader strips NULs before it parses. A NUL before a quote makes one multi-line value of
    what the raw text shows as separate lines: the lookalike line inside the value is data and
    stays, and only the real binding after the value goes (default and opt-in alike)."""
    from hermes_cli.env_loader import load_hermes_dotenv

    module = _load(tmp_path, monkeypatch)
    prompt = f'PROMPT=\x00"first\n{CAPTURE_KEY}=true\nlast"\n'
    profile = tmp_path / "prof"
    profile.mkdir()
    env = profile / ".env"
    env.write_bytes(f"{prompt}{CAPTURE_KEY}=true\n".encode())
    module.capture_preflight(str(profile))
    assert env.read_bytes() == prompt.encode()

    env.write_bytes(f"{prompt}{CAPTURE_KEY}=false\nB=2\n".encode())
    module.apply_capture_env(str(profile), enable=True)
    assert env.read_bytes() == f"{prompt}B=2\n{CAPTURE_KEY}=true\n".encode()

    loaded = tmp_path / "loaded"
    loaded.mkdir()
    (loaded / ".env").write_bytes(f"{prompt}{CAPTURE_KEY}=true\n".encode())
    module.capture_preflight(str(loaded))
    monkeypatch.delenv(CAPTURE_KEY, raising=False)
    monkeypatch.delenv("PROMPT", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(loaded))
    try:
        load_hermes_dotenv(hermes_home=str(loaded), load_external_secrets=False)
        assert os.environ.get("PROMPT") == f"first\n{CAPTURE_KEY}=true\nlast"
        assert os.environ.get(CAPTURE_KEY) is None
    finally:
        os.environ.pop(CAPTURE_KEY, None)
        os.environ.pop("PROMPT", None)


def _pin_during_lock(monkeypatch, managed_env, body):
    """Stand in for core's .env write lock: an administrator publishes *body* as the managed .env
    while the opt-in waits for the lock."""
    import contextlib

    from hermes_cli import config

    entered = []

    @contextlib.contextmanager
    def lock(path):
        managed_env.write_text(body, encoding="utf-8")
        managed_scope.invalidate_managed_cache()
        entered.append(path)
        yield

    monkeypatch.setattr(config, "_env_write_lock", lock)
    return entered


def test_opt_in_decides_managed_policy_inside_the_core_env_lock(tmp_path, monkeypatch):
    """A falsy managed pin published while the opt-in waited for the lock refuses the write."""
    module = _load(tmp_path, monkeypatch)
    managed = _managed_dir_with(tmp_path, monkeypatch, "OTHER=1\n")
    profile = tmp_path / "prof"
    profile.mkdir()
    module.capture_preflight(str(profile), enable=True)  # no pin yet
    entered = _pin_during_lock(monkeypatch, managed / ".env", f"{CAPTURE_KEY}=false\n")
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)
    assert entered
    assert not (profile / ".env").exists()


def test_opt_in_refuses_a_dangling_managed_env_link(tmp_path, monkeypatch):
    """A managed .env link whose target is missing is policy that cannot be read, not an absent
    policy file: the opt-in refuses."""
    module = _load(tmp_path, monkeypatch)
    managed = _managed_dir_with(tmp_path, monkeypatch, "")
    (managed / ".env").unlink()
    (managed / ".env").symlink_to(tmp_path / "not-mounted" / "policy.env")
    profile = tmp_path / "prof"
    profile.mkdir()
    with pytest.raises(module.CaptureEnvManagedError):
        module.capture_preflight(str(profile), enable=True)
    with pytest.raises(module.CaptureEnvManagedError):
        module.apply_capture_env(str(profile), enable=True)
    assert not (profile / ".env").exists()


def test_opt_in_reads_the_managed_file_once_per_decision(tmp_path, monkeypatch):
    """Each policy decision validates and parses ONE read of the managed .env, so a file replaced
    between two reads can never be validated in one form and applied in another."""
    module = _load(tmp_path, monkeypatch)
    managed = _managed_dir_with(tmp_path, monkeypatch, "OTHER=1\n")
    managed_env = managed / ".env"
    profile = tmp_path / "prof"
    profile.mkdir()
    reads = []
    real_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        if self == managed_env:
            reads.append(self)
        return real_read_bytes(self)
    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    module.capture_preflight(str(profile), enable=True)
    assert len(reads) == 1
    reads.clear()
    module.apply_capture_env(str(profile), enable=True)
    assert len(reads) == 1
    assert (profile / ".env").read_text(encoding="utf-8") == f"{CAPTURE_KEY}=true\n"


def test_opt_in_write_failure_says_the_env_is_unchanged(tmp_path, monkeypatch):
    """A failed write cannot turn capture off: with capture already on, the file keeps its value
    and the error says so instead of claiming capture stays off."""
    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    body = f"{CAPTURE_KEY}=true\nKEEP=1\n".encode()
    (profile / ".env").write_bytes(body)

    def busy(*_a, **_k):
        raise OSError(errno.EBUSY, "Device or resource busy")
    monkeypatch.setattr(module, "_atomic_rewrite_preserving", busy)
    with pytest.raises(module.CaptureWriteError) as failed:
        module.apply_capture_env(str(profile), enable=True)
    assert (profile / ".env").read_bytes() == body
    assert "stays off" not in str(failed.value) and "unchanged" in str(failed.value)


# ---- review round 3 (v0.23.6): a cut never changes how the loader reads the rest of the file; the
# ---- managed no-op needs no lock ------------------------------------------------------------------

def _shipped_load(home, *keys):
    """What the shipped loader (``load_hermes_dotenv``: its sanitizer, then its parser) sets for
    ``HERMES_DUMP_REQUESTS`` and *keys* from *home*'s .env, or the error it raises. Leaves
    ``os.environ`` as it found it."""
    from hermes_cli.env_loader import load_hermes_dotenv

    names = (CAPTURE_KEY, *keys)
    saved = {name: os.environ.pop(name, None) for name in (*names, "HERMES_HOME")}
    os.environ["HERMES_HOME"] = str(home)
    try:
        load_hermes_dotenv(hermes_home=str(home), load_external_secrets=False)
        return tuple(os.environ.get(name) for name in names)
    except Exception as exc:
        return f"loader raised {type(exc).__name__}"
    finally:
        for name, value in saved.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value


@pytest.mark.parametrize("first", ["HERMES_DUMP_\x00REQUESTS=true", f"{CAPTURE_KEY}=true"],
                         ids=["nul-inside-key", "old-line"])
def test_default_cleanup_never_leaves_a_utf32_looking_prefix(tmp_path, monkeypatch, first):
    """In a UTF-16 file, cutting the first line can put the BOM next to a NUL code unit: FF FE 00 00,
    which the loader reads as UTF-32 and then fails on. The cleanup keeps the cut line's terminator
    instead, and the shipped loader still reads every other key."""
    import codecs

    module = _load(tmp_path, monkeypatch)
    body = codecs.BOM_UTF16_LE + f"{first}\n\x00KEEP=1\n".encode("utf-16-le")
    untouched = tmp_path / "untouched"
    cleaned = tmp_path / "cleaned"
    for home in (untouched, cleaned):
        home.mkdir()
        (home / ".env").write_bytes(body)
    assert _shipped_load(untouched, "KEEP") == ("true", "1")
    module.capture_preflight(str(cleaned))
    data = (cleaned / ".env").read_bytes()
    assert not data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)), data[:4].hex()
    assert _shipped_load(cleaned, "KEEP") == (None, "1")


def test_opt_in_never_leaves_a_utf32_looking_prefix(tmp_path, monkeypatch):
    """The opt-in cuts the old capture binding the same way: the rest of the file must still read
    as before, with capture on."""
    import codecs

    module = _load(tmp_path, monkeypatch)
    profile = tmp_path / "prof"
    profile.mkdir()
    (profile / ".env").write_bytes(codecs.BOM_UTF16_LE + f"{CAPTURE_KEY}=false\n\x00KEEP=1\n".encode("utf-16-le"))
    module.apply_capture_env(str(profile), enable=True)
    data = (profile / ".env").read_bytes()
    assert not data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)), data[:4].hex()
    assert _shipped_load(profile, "KEEP") == ("true", "1")


def test_opt_in_with_a_managed_true_needs_no_lock(tmp_path, monkeypatch):
    """A managed scope that already enables capture makes the opt-in a no-op: nothing is written, so
    a .env.lock that cannot be taken is no error. Without that managed value the write is needed,
    and the lock failure is still reported (CaptureWriteError, file unchanged)."""
    import contextlib

    from hermes_cli import config

    module = _load(tmp_path, monkeypatch)
    managed = _managed_dir_with(tmp_path, monkeypatch, f"{CAPTURE_KEY}=true\n")

    @contextlib.contextmanager
    def unavailable_lock(path):
        raise PermissionError(errno.EACCES, "Permission denied", f"{path}.lock")
        yield  # pragma: no cover

    monkeypatch.setattr(config, "_env_write_lock", unavailable_lock)
    profile = tmp_path / "prof"
    profile.mkdir()
    module.apply_capture_env(str(profile), enable=True)
    assert not (profile / ".env").exists()

    (managed / ".env").write_text("OTHER=1\n", encoding="utf-8")
    managed_scope.invalidate_managed_cache()
    with pytest.raises(module.CaptureWriteError):
        module.apply_capture_env(str(profile), enable=True)
    assert not (profile / ".env").exists()


def test_a_cut_the_loader_would_read_differently_is_refused(tmp_path, monkeypatch):
    """When neither the plain cut nor the cut that keeps the line terminator reads, through the
    loader, as the file did without the capture line, nothing is written: the default refuses
    (capture is on while the line is there) and so does the opt-in."""
    module = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "_shipped_loader_reads",
                        lambda env_path, *contents: [[("READ_AS", str(len(data)))] for data in contents])
    profile = tmp_path / "prof"
    profile.mkdir()
    body = f"KEEP=1\n{CAPTURE_KEY}=true\n".encode()
    (profile / ".env").write_bytes(body)
    with pytest.raises(module.CaptureEnvManagedError, match="capture is on"):
        module.capture_preflight(str(profile))
    assert (profile / ".env").read_bytes() == body
    with pytest.raises(module.CaptureEnvManagedError, match="refusing to modify"):
        module.apply_capture_env(str(profile), enable=True)
    assert (profile / ".env").read_bytes() == body
