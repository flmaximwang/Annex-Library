"""Cross-platform portability tests (Windows locking, paths, stdio, export)."""

from __future__ import annotations

import ast
import contextlib
import errno
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from annex_library import _locking
from annex_library import catalog as catalog_mod
from annex_library import cli as cli_mod
from annex_library import config as config_mod
from annex_library import export as export_mod
from annex_library import index as index_mod
from annex_library import writes as writes_mod
from tests.fixtures import is_windows_symlink_privilege_error

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "annex_library"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


class _FakeMsvcrt:
    """Minimal ``msvcrt`` stand-in recording ``locking`` calls."""

    LK_UNLCK = 0
    LK_NBLCK = 2

    def __init__(
        self,
        *,
        fail_attempts: int | None = 0,
        error_without_errno: bool = False,
        winerror: int | None = None,
    ) -> None:
        self.fail_attempts = fail_attempts
        self.error_without_errno = error_without_errno
        self.winerror = winerror
        self.calls: list[tuple[int, int]] = []
        self.locked = False

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls.append((mode, nbytes))
        if mode == self.LK_NBLCK:
            if self.fail_attempts is None or self.fail_attempts > 0:
                if self.fail_attempts is not None:
                    self.fail_attempts -= 1
                if self.error_without_errno:
                    exc = OSError("another process holds the lock")
                else:
                    exc = OSError(errno.EACCES, os.strerror(errno.EACCES))
                if self.winerror is not None:
                    exc.winerror = self.winerror
                raise exc
            assert not self.locked
            self.locked = True
            return
        if mode == self.LK_UNLCK:
            assert self.locked
            self.locked = False
            return
        raise AssertionError(f"unexpected locking mode {mode!r}")


@contextlib.contextmanager
def _simulate_windows_locking(monkeypatch, fake: _FakeMsvcrt):
    monkeypatch.setattr(_locking, "fcntl", None)
    monkeypatch.setattr(_locking, "msvcrt", fake)
    yield fake


# --------------------------------------------------------------------------- #
# File locking
# --------------------------------------------------------------------------- #


def _top_level_fcntl_import(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import) and any(
            alias.name == "fcntl" for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == "fcntl":
            return True
    return False


def test_index_and_writes_have_no_unconditional_fcntl_import():
    assert not _top_level_fcntl_import(SRC_DIR / "index.py")
    assert not _top_level_fcntl_import(SRC_DIR / "writes.py")
    assert index_mod.exclusive_file_lock is _locking.exclusive_file_lock
    assert writes_mod.exclusive_file_lock is _locking.exclusive_file_lock
    assert "fcntl" not in vars(index_mod)
    assert "fcntl" not in vars(writes_mod)


@pytest.mark.skipif(_locking.fcntl is None, reason="POSIX flock backend unavailable")
def test_posix_exclusive_file_lock_excludes_other_handle(tmp_path):
    fcntl = _locking.fcntl
    lock_path = tmp_path / "index.lock"
    with lock_path.open("a+b") as handle:
        with _locking.exclusive_file_lock(handle):
            with lock_path.open("a+b") as other:
                with pytest.raises(OSError):
                    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with lock_path.open("a+b") as other:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(other.fileno(), fcntl.LOCK_UN)


def test_msvcrt_lock_initializes_empty_file(monkeypatch, tmp_path):
    fake = _FakeMsvcrt()
    lock_path = tmp_path / "empty.lock"
    lock_path.write_bytes(b"")
    with _simulate_windows_locking(monkeypatch, fake):
        with lock_path.open("a+b") as handle:
            with _locking.exclusive_file_lock(handle):
                assert fake.locked is True
                assert lock_path.read_bytes() == b"\0"
    assert fake.locked is False
    assert [mode for mode, _ in fake.calls] == [fake.LK_NBLCK, fake.LK_UNLCK]
    assert all(nbytes == 1 for _, nbytes in fake.calls)


def test_msvcrt_lock_preserves_non_empty_file(monkeypatch, tmp_path):
    fake = _FakeMsvcrt()
    lock_path = tmp_path / "existing.lock"
    lock_path.write_bytes(b"ab")
    with _simulate_windows_locking(monkeypatch, fake):
        with lock_path.open("a+b") as handle:
            with _locking.exclusive_file_lock(handle):
                assert lock_path.read_bytes() == b"ab"
    assert lock_path.read_bytes() == b"ab"


def test_msvcrt_lock_retries_on_eacces(monkeypatch, tmp_path):
    fake = _FakeMsvcrt(fail_attempts=2)
    lock_path = tmp_path / "retry.lock"
    with _simulate_windows_locking(monkeypatch, fake):
        with lock_path.open("a+b") as handle:
            with _locking.exclusive_file_lock(handle, timeout=5.0):
                assert fake.locked is True
    assert [mode for mode, _ in fake.calls] == [
        fake.LK_NBLCK,
        fake.LK_NBLCK,
        fake.LK_NBLCK,
        fake.LK_UNLCK,
    ]


def test_msvcrt_lock_retries_on_winerror(monkeypatch, tmp_path):
    fake = _FakeMsvcrt(
        fail_attempts=1, error_without_errno=True, winerror=33
    )
    lock_path = tmp_path / "winerror.lock"
    with _simulate_windows_locking(monkeypatch, fake):
        with lock_path.open("a+b") as handle:
            with _locking.exclusive_file_lock(handle, timeout=5.0):
                assert fake.locked is True
    assert [mode for mode, _ in fake.calls] == [
        fake.LK_NBLCK,
        fake.LK_NBLCK,
        fake.LK_UNLCK,
    ]


def test_msvcrt_lock_unlocks_when_body_raises(monkeypatch, tmp_path):
    fake = _FakeMsvcrt()
    lock_path = tmp_path / "body-error.lock"
    with _simulate_windows_locking(monkeypatch, fake):
        with lock_path.open("a+b") as handle:
            with pytest.raises(RuntimeError, match="boom"):
                with _locking.exclusive_file_lock(handle):
                    assert fake.locked is True
                    raise RuntimeError("boom")
    assert fake.locked is False
    assert [mode for mode, _ in fake.calls] == [fake.LK_NBLCK, fake.LK_UNLCK]


def test_msvcrt_lock_times_out(monkeypatch, tmp_path):
    fake = _FakeMsvcrt(fail_attempts=None)
    lock_path = tmp_path / "timeout.lock"
    with _simulate_windows_locking(monkeypatch, fake):
        with lock_path.open("a+b") as handle:
            with pytest.raises(TimeoutError, match="Timed out waiting for file lock"):
                with _locking.exclusive_file_lock(handle, timeout=0.01):
                    pytest.fail("body must not run after a lock timeout")
    assert fake.locked is False
    assert fake.calls
    assert all(mode == fake.LK_NBLCK for mode, _ in fake.calls)


def test_lock_without_backend_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(_locking, "fcntl", None)
    monkeypatch.setattr(_locking, "msvcrt", None)
    with (tmp_path / "no-backend.lock").open("a+b") as handle:
        with pytest.raises(RuntimeError, match="No supported file locking backend"):
            with _locking.exclusive_file_lock(handle):
                pass


def test_index_lock_uses_cross_platform_backend(monkeypatch, tmp_path):
    fake = _FakeMsvcrt()
    index_path = tmp_path / "index.sqlite3"
    with _simulate_windows_locking(monkeypatch, fake):
        entered = False
        with index_mod.index_lock(index_path):
            entered = True
            assert fake.locked is True
    assert entered is True
    assert fake.locked is False
    assert any(mode == fake.LK_NBLCK for mode, _ in fake.calls)
    assert any(mode == fake.LK_UNLCK for mode, _ in fake.calls)
    assert (tmp_path / "index.sqlite3.lock").exists()


# --------------------------------------------------------------------------- #
# CRLF handling in execute_write
# --------------------------------------------------------------------------- #


class _FakeWriteManager:
    def __init__(self, root: Path) -> None:
        self.index = SimpleNamespace(library_root=root)
        self._lock = threading.RLock()
        self.refresh_calls = 0

    def refresh_now(self) -> None:
        self.refresh_calls += 1


def test_execute_write_strips_crlf_from_git_dir(monkeypatch, tmp_path):
    root = tmp_path / "repo"
    git_dir = root / ".git"
    git_dir.mkdir(parents=True)
    manager = _FakeWriteManager(root)
    prepare_roots: list[Path] = []

    def fake_git(root_arg, *args, check=True):
        if args[:2] == ("rev-parse", "--absolute-git-dir"):
            return SimpleNamespace(
                returncode=0,
                stdout=os.fsencode(str(git_dir)) + b"\r\n",
                stderr=b"",
            )
        if args[:2] == ("rev-parse", "--show-prefix"):
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if args[:2] == ("ls-files", "--unmerged"):
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if args and args[0] == "log":
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected git arguments: {args!r}")

    def prepare(root_arg: Path):
        prepare_roots.append(root_arg)
        return writes_mod.WritePlan(locator={"entry_id": "probe"})

    monkeypatch.setattr(writes_mod, "_git", fake_git)
    result = writes_mod.execute_write(
        manager, "edit", "request-1", {"key": "value"}, prepare
    )
    assert result == {
        "status": "unchanged",
        "commit_sha": None,
        "request_id": "request-1",
        "entry_id": "probe",
    }
    assert prepare_roots == [root]
    assert manager.refresh_calls == 1
    assert (git_dir / "annex-library-write.lock").is_file()
    assert not Path(str(git_dir) + "\r").exists()


# --------------------------------------------------------------------------- #
# Windows core.symlinks=false pointer files
# --------------------------------------------------------------------------- #


def test_probe_local_present_annex_pointer_without_target(tmp_path):
    pointer = tmp_path / "pointer.pdf"
    pointer.write_bytes(b"/annex/objects/abc/SHA256E--0123/pointer.pdf\n")
    assert catalog_mod.probe_local_present(pointer) is False


def test_probe_local_present_relative_pointer_missing_target(tmp_path):
    bundle = tmp_path / "DOI" / "DOI-10.1000_test"
    bundle.mkdir(parents=True)
    pointer = bundle / "paper.pdf"
    pointer.write_bytes(
        b"../../.git/annex/objects/ab/cd/SHA256E--0123/paper.pdf\r\n"
    )
    assert catalog_mod.probe_local_present(pointer) is False


def test_probe_local_present_relative_pointer_existing_target(tmp_path):
    bundle = tmp_path / "DOI" / "DOI-10.1000_test"
    bundle.mkdir(parents=True)
    target = (
        tmp_path
        / ".git"
        / "annex"
        / "objects"
        / "ab"
        / "cd"
        / "SHA256E--0123"
        / "paper.pdf"
    )
    target.parent.mkdir(parents=True)
    target.write_bytes(b"annex content")
    pointer = bundle / "paper.pdf"
    pointer.write_bytes(
        b"../../.git/annex/objects/ab/cd/SHA256E--0123/paper.pdf\n"
    )
    assert catalog_mod.probe_local_present(pointer) is True


def test_probe_local_present_direct_annex_objects_pointer(tmp_path):
    bundle = tmp_path / "DOI" / "DOI-10.1000_test"
    bundle.mkdir(parents=True)
    target = bundle / ".git" / "annex" / "objects" / "ab" / "cd" / "paper.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"annex content")
    pointer = bundle / "paper.pdf"
    pointer.write_bytes(
        b".git/annex/objects/ab/cd/paper.pdf\n"
    )
    assert catalog_mod.probe_local_present(pointer) is True


def test_probe_local_present_keeps_small_regular_files(tmp_path):
    text_file = tmp_path / "notes.txt"
    text_file.write_bytes(b"ordinary notes\n")
    pdf_file = tmp_path / "paper.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n")
    empty_file = tmp_path / "empty.txt"
    empty_file.write_bytes(b"")
    assert catalog_mod.probe_local_present(text_file) is True
    assert catalog_mod.probe_local_present(pdf_file) is True
    assert catalog_mod.probe_local_present(empty_file) is True
    assert catalog_mod.probe_local_present(tmp_path / "missing.pdf") is False


# --------------------------------------------------------------------------- #
# UTF-8 stdio reconfiguration
# --------------------------------------------------------------------------- #


class _FakeStream:
    def __init__(
        self,
        encoding: str,
        *,
        reconfigure_error: Exception | None = None,
        with_reconfigure: bool = True,
    ) -> None:
        self.encoding = encoding
        self.reconfigure_error = reconfigure_error
        self.reconfigure_calls: list[dict] = []
        if with_reconfigure:
            self.reconfigure = self._reconfigure

    def _reconfigure(self, **kwargs) -> None:
        self.reconfigure_calls.append(kwargs)
        if self.reconfigure_error is not None:
            raise self.reconfigure_error


def _run_configure_stdio(monkeypatch, platform, stdout, stderr) -> None:
    monkeypatch.setattr(
        cli_mod,
        "sys",
        SimpleNamespace(platform=platform, stdout=stdout, stderr=stderr),
    )
    cli_mod._configure_stdio()


def test_configure_stdio_reconfigures_windows_non_utf8_streams(monkeypatch):
    stdout = _FakeStream("cp1252")
    stderr = _FakeStream("cp437")
    _run_configure_stdio(monkeypatch, "win32", stdout, stderr)
    expected = [{"encoding": "utf-8", "errors": "replace"}]
    assert stdout.reconfigure_calls == expected
    assert stderr.reconfigure_calls == expected


@pytest.mark.parametrize("encoding", ["utf-8", "UTF-8", "utf8"])
def test_configure_stdio_leaves_utf8_streams_untouched(monkeypatch, encoding):
    stdout = _FakeStream(encoding)
    stderr = _FakeStream(encoding)
    _run_configure_stdio(monkeypatch, "win32", stdout, stderr)
    assert stdout.reconfigure_calls == []
    assert stderr.reconfigure_calls == []


def test_configure_stdio_ignores_streams_without_reconfigure(monkeypatch):
    stdout = SimpleNamespace(encoding="cp1252")
    stderr = _FakeStream("cp1252")
    _run_configure_stdio(monkeypatch, "win32", stdout, stderr)
    assert stderr.reconfigure_calls == [{"encoding": "utf-8", "errors": "replace"}]


@pytest.mark.parametrize(
    "error", [OSError("redirected stream"), ValueError("closed stream")]
)
def test_configure_stdio_swallows_reconfigure_errors(monkeypatch, error):
    stdout = _FakeStream("cp1252", reconfigure_error=error)
    stderr = _FakeStream("cp1252", reconfigure_error=error)
    _run_configure_stdio(monkeypatch, "win32", stdout, stderr)
    assert stdout.reconfigure_calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert stderr.reconfigure_calls == [{"encoding": "utf-8", "errors": "replace"}]


def test_configure_stdio_does_nothing_on_posix(monkeypatch):
    stdout = _FakeStream("cp1252")
    stderr = _FakeStream("cp1252")
    _run_configure_stdio(monkeypatch, "linux", stdout, stderr)
    assert stdout.reconfigure_calls == []
    assert stderr.reconfigure_calls == []


# --------------------------------------------------------------------------- #
# Windows cache directory
# --------------------------------------------------------------------------- #


def _default_index_path(monkeypatch, platform: str, env: dict[str, str]) -> Path:
    monkeypatch.setattr(config_mod, "sys", SimpleNamespace(platform=platform))
    for name in ("ANNEX_LIBRARY_INDEX", "XDG_CACHE_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return config_mod.default_index_path()


def test_default_index_path_uses_localappdata_on_windows(monkeypatch, tmp_path):
    local = tmp_path / "LocalAppData"
    assert _default_index_path(monkeypatch, "win32", {"LOCALAPPDATA": str(local)}) == (
        local / "annex-library" / config_mod.INDEX_FILENAME
    )


def test_default_index_path_respects_xdg_cache_home_on_windows(
    monkeypatch, tmp_path
):
    xdg = tmp_path / "xdg-cache"
    local = tmp_path / "LocalAppData"
    assert _default_index_path(
        monkeypatch,
        "win32",
        {"XDG_CACHE_HOME": str(xdg), "LOCALAPPDATA": str(local)},
    ) == (xdg / "annex-library" / config_mod.INDEX_FILENAME)


def test_default_index_path_windows_fallback_without_env(monkeypatch):
    assert _default_index_path(monkeypatch, "win32", {}) == (
        Path.home() / ".cache" / "annex-library" / config_mod.INDEX_FILENAME
    )


def test_default_index_path_windows_ignores_empty_localappdata(monkeypatch):
    assert _default_index_path(monkeypatch, "win32", {"LOCALAPPDATA": ""}) == (
        Path.home() / ".cache" / "annex-library" / config_mod.INDEX_FILENAME
    )


def test_default_index_path_keeps_annex_index_override(monkeypatch, tmp_path):
    override = tmp_path / "custom" / "index.sqlite3"
    local = tmp_path / "LocalAppData"
    assert _default_index_path(
        monkeypatch,
        "win32",
        {"ANNEX_LIBRARY_INDEX": str(override), "LOCALAPPDATA": str(local)},
    ) == override


def test_default_index_path_keeps_macos_cache_location(monkeypatch):
    assert _default_index_path(monkeypatch, "darwin", {}) == (
        Path.home() / "Library" / "Caches" / "annex-library" / config_mod.INDEX_FILENAME
    )


def test_default_index_path_isolates_multiple_libraries(monkeypatch, tmp_path):
    for var in ("ANNEX_LIBRARY_INDEX", "XDG_CACHE_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)

    lib_a = tmp_path / "a" / "Library"
    lib_b = tmp_path / "b" / "Library"
    lib_a.mkdir(parents=True)
    lib_b.mkdir(parents=True)
    symlink_a = tmp_path / "alias-library"
    symlink_created = False
    try:
        symlink_a.symlink_to(lib_a, target_is_directory=True)
        symlink_created = True
    except OSError as exc:
        if not is_windows_symlink_privilege_error(exc):
            raise

    monkeypatch.setattr(config_mod.sys, "platform", "darwin")
    path_a = config_mod.default_index_path(lib_a)
    path_b = config_mod.default_index_path(lib_b)
    assert path_a != path_b
    if symlink_created:
        assert config_mod.default_index_path(symlink_a) == path_a
    assert path_a.parent == Path.home() / "Library" / "Caches" / "annex-library"
    assert path_a.name.startswith("Library-")
    assert path_a.suffix == ".sqlite3"
    assert len(path_a.stem.removeprefix("Library-")) == 12


def test_default_index_path_hash_respects_override_and_sanitizes_name(monkeypatch, tmp_path):
    monkeypatch.delenv("ANNEX_LIBRARY_INDEX", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    xdg = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
    weird = tmp_path / "知识库"
    weird.mkdir()

    hashed = config_mod.default_index_path(weird)
    assert hashed.parent == xdg / "annex-library"
    assert hashed.name.startswith("library-")
    assert hashed.suffix == ".sqlite3"

    override = tmp_path / "override.sqlite3"
    monkeypatch.setenv("ANNEX_LIBRARY_INDEX", str(override))
    assert config_mod.default_index_path(weird) == override


def test_config_from_env_uses_per_library_default_index(monkeypatch, tmp_path):
    for var in ("ANNEX_LIBRARY_INDEX", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    lib = tmp_path / "Cheatsheet"
    lib.mkdir()

    cfg = config_mod.Config.from_env(library_root=lib)
    assert cfg.index_path == config_mod.default_index_path(lib).resolve()
    assert cfg.index_path.name.startswith("Cheatsheet-")

    explicit = tmp_path / "custom.sqlite3"
    cfg_explicit = config_mod.Config.from_env(library_root=lib, index_path=explicit)
    assert cfg_explicit.index_path == explicit.resolve()


# --------------------------------------------------------------------------- #
# PowerShell UTF-8 export and shortcut fallback
# --------------------------------------------------------------------------- #


def test_powershell_script_reads_payload_as_utf8_file():
    script = export_mod._PS_SCRIPT
    assert "[System.IO.File]::ReadAllText" in script
    assert "[System.Text.Encoding]::UTF8" in script
    assert "Get-Content -LiteralPath $env:ANNEX_LIBRARY_EXPORT_LNK_PAYLOAD" not in script


def test_try_create_windows_shortcuts_falls_back_to_pwsh(monkeypatch, tmp_path):
    calls: list[str] = []
    payload_paths: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        payload = kwargs["env"][export_mod._PS_PAYLOAD_ENV]
        payload_paths.append(payload)
        assert Path(payload).is_file()
        if cmd[0] == "powershell":
            raise FileNotFoundError("powershell is not installed")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(
        export_mod, "subprocess", SimpleNamespace(run=fake_run)
    )
    monkeypatch.setattr(
        export_mod,
        "shutil",
        SimpleNamespace(
            which=lambda name: "/fake/pwsh" if name == "pwsh" else None
        ),
    )
    items = [(tmp_path / "entry.lnk", tmp_path / "target")]
    assert export_mod._try_create_windows_shortcuts(items) is True
    assert calls == ["powershell", "pwsh"]
    assert len(payload_paths) == 2
    assert not Path(payload_paths[-1]).exists()


def test_try_create_windows_shortcuts_returns_false_when_both_missing(
    monkeypatch, tmp_path
):
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        raise FileNotFoundError(f"{cmd[0]} is not installed")

    monkeypatch.setattr(
        export_mod, "subprocess", SimpleNamespace(run=fake_run)
    )
    monkeypatch.setattr(
        export_mod, "shutil", SimpleNamespace(which=lambda name: None)
    )
    items = [(tmp_path / "entry.lnk", tmp_path / "target")]
    assert export_mod._try_create_windows_shortcuts(items) is False
    assert calls == ["powershell"]


def test_try_create_windows_shortcuts_returns_false_when_pwsh_also_missing(
    monkeypatch, tmp_path
):
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        raise FileNotFoundError(f"{cmd[0]} is not installed")

    monkeypatch.setattr(
        export_mod, "subprocess", SimpleNamespace(run=fake_run)
    )
    monkeypatch.setattr(
        export_mod,
        "shutil",
        SimpleNamespace(
            which=lambda name: "/fake/pwsh" if name == "pwsh" else None
        ),
    )
    items = [(tmp_path / "entry.lnk", tmp_path / "target")]
    assert export_mod._try_create_windows_shortcuts(items) is False
    assert calls == ["powershell", "pwsh"]


def test_try_create_windows_shortcuts_stops_on_nonzero_exit(monkeypatch, tmp_path):
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(
        export_mod, "subprocess", SimpleNamespace(run=fake_run)
    )
    items = [(tmp_path / "entry.lnk", tmp_path / "target")]
    assert export_mod._try_create_windows_shortcuts(items) is False
    assert calls == ["powershell"]


def test_try_create_windows_shortcuts_returns_false_on_os_error(
    monkeypatch, tmp_path
):
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        raise OSError("cannot start PowerShell")

    monkeypatch.setattr(
        export_mod, "subprocess", SimpleNamespace(run=fake_run)
    )
    items = [(tmp_path / "entry.lnk", tmp_path / "target")]
    assert export_mod._try_create_windows_shortcuts(items) is False
    assert calls == ["powershell"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("CON", "CON_"),
        ("nul", "nul_"),
        ("AUX", "AUX_"),
        ("PRN", "PRN_"),
        ("COM1", "COM1_"),
        ("com9.log", "com9_.log"),
        ("COM1.txt", "COM1_.txt"),
        ("LPT1", "LPT1_"),
        ("lpt9.PDF", "lpt9_.PDF"),
    ],
)
def test_sanitize_component_guards_windows_reserved_names(raw, expected):
    assert export_mod._sanitize_component(raw) == expected


@pytest.mark.parametrize(
    "name",
    [
        "DOI-10.1002_smll.202311661",
        "entry",
        "console",
        "COM10",
        "LPT0",
        "COM1_copy",
    ],
)
def test_sanitize_component_keeps_non_reserved_names(name):
    assert export_mod._sanitize_component(name) == name
