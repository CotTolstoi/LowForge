import os
import stat
from pathlib import Path

from router.repl.edit_apply import apply_batch
from router.repl.session import (
    ensure_container_readable,
    is_wsl,
    is_wsl_mnt_path,
    resolve_ext4_run_dir,
)
from router.workspace import SPEC_SMOKE_PATH, Workspace


def test_wsl_and_mnt_detection_and_ext4_staging_path(tmp_path: Path) -> None:
    proc_wsl = tmp_path / "proc_version_wsl"
    proc_wsl.write_text("Linux version 5.15.153.1-microsoft-standard-WSL2 (gcc) #1 SMP", encoding="utf-8")
    proc_native = tmp_path / "proc_version_linux"
    proc_native.write_text("Linux version 6.8.0-generic (gcc) #1 SMP", encoding="utf-8")

    assert is_wsl_mnt_path("/mnt/c/Users/dev/project") is True
    assert is_wsl_mnt_path("/mnt/d/repo") is True
    assert is_wsl_mnt_path("/home/dev/project") is False
    assert is_wsl_mnt_path("/mnt/data/project") is False

    if os.name == "posix":
        assert is_wsl(proc_wsl) is True
        assert is_wsl(proc_native) is False

        staged_dir, is_staged = resolve_ext4_run_dir(
            Path("/mnt/c/Users/dev/repo"),
            Path("/mnt/c/Users/dev/store/runs/r1"),
            "r1",
            cache_root=tmp_path / "ext4_cache",
            proc_version=proc_wsl,
        )
        assert is_staged is True
        assert staged_dir == tmp_path / "ext4_cache" / "r1"

        native_dir, not_staged = resolve_ext4_run_dir(
            Path("/home/dev/repo"),
            Path("/home/dev/store/runs/r1"),
            "r1",
            cache_root=tmp_path / "ext4_cache",
            proc_version=proc_wsl,
        )
        assert not_staged is False
        assert native_dir == Path("/home/dev/store/runs/r1")


def test_ensure_container_readable_permissions_and_clean_publish_excludes_lowforge(tmp_path: Path) -> None:
    src = tmp_path / "mnt_repo"
    ext4_run = tmp_path / "ext4_cache" / "run1"
    src.mkdir()
    (src / "existing.py").write_text("VAL = 1\n", encoding="utf-8")

    ws = Workspace(src, ext4_run)
    # Simulate restrictive root umask permissions on staged work/
    if os.name == "posix":
        (ws.work / "sub").mkdir(mode=0o700)
        (ws.work / "sub" / "secret_mode.py").write_text("X = 1\n", encoding="utf-8")
        os.chmod(ws.work / "sub" / "secret_mode.py", 0o600)
        ensure_container_readable(ws.work)
        assert stat.S_IMODE(ws.work.stat().st_mode) == 0o755
        assert stat.S_IMODE((ws.work / "sub").stat().st_mode) == 0o755
        assert stat.S_IMODE((ws.work / "sub" / "secret_mode.py").stat().st_mode) == 0o644
        (ws.work / "sub" / "secret_mode.py").unlink()
        (ws.work / "sub").rmdir()

    res = apply_batch(
        ws,
        [
            {"type": "edit", "path": "existing.py", "old": "VAL = 1", "new": "VAL = 2"},
            {"type": "write", "path": "pkg/new_file.py", "content": "CREATED = True\n"},
            {"type": "write", "path": SPEC_SMOKE_PATH, "content": "from existing import VAL\n\ndef test_r1():\n    assert VAL == 2\n"},
        ],
        allow_spec_smoke=True,
    )
    assert sorted(res.committed) == [SPEC_SMOKE_PATH, "existing.py", "pkg/new_file.py"]
    if os.name == "posix":
        ensure_container_readable(ws.work)
        assert stat.S_IMODE((ws.work / "pkg").stat().st_mode) == 0o755
        assert stat.S_IMODE((ws.work / "pkg" / "new_file.py").stat().st_mode) == 0o644

    # Export back via workspace.changes() / workspace.publish(), excluding .lowforge
    assert ws.changes() == ["existing.py", "pkg/new_file.py"]
    published = ws.publish()
    assert published == ["existing.py", "pkg/new_file.py"]
    assert (src / "existing.py").read_text(encoding="utf-8") == "VAL = 2\n"
    assert (src / "pkg" / "new_file.py").read_text(encoding="utf-8") == "CREATED = True\n"
    assert not (src / ".lowforge").exists()
