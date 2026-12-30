"""Windows Desktop App extraction, process shutdown, retry swap, and shortcuts."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile

import psutil

from siada.desktop_app import paths


def _extract_safe_zip(archive: Path, target: Path) -> None:
    """Extract a Windows archive while blocking path traversal and symlinks."""
    with zipfile.ZipFile(archive) as zf:
        for entry in zf.infolist():
            raw_name = entry.filename.replace("\\", "/")
            name = PurePosixPath(raw_name)
            mode = entry.external_attr >> 16
            if (
                name.is_absolute()
                or ".." in name.parts
                or ":" in raw_name
                or not name.parts
                or stat.S_ISLNK(mode)
            ):
                raise RuntimeError(f"Unsafe archive member: {entry.filename!r}")
            dest = target.joinpath(*name.parts)
            if entry.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(entry) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out)


def _locate_extracted_app_dir(stage: Path) -> Path:
    nested = stage / paths.APP_NAME
    if (nested / "Siada.exe").is_file():
        return nested
    if (stage / "Siada.exe").is_file():
        return stage
    raise RuntimeError("Extracted Windows archive does not contain Siada.exe.")


def _path_is_within(candidate: str, root: Path) -> bool:
    try:
        cand_norm = os.path.normcase(os.path.abspath(candidate))
        root_norm = os.path.normcase(os.path.abspath(str(root)))
        return os.path.commonpath([cand_norm, root_norm]) == root_norm
    except ValueError:
        return False


def stop_running_processes(install_dir: Path, timeout_seconds: float = 10.0) -> list[int]:
    """Terminate running processes whose executable lives under install_dir."""
    targets: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "exe"]):
        exe = proc.info.get("exe")
        if not exe:
            continue
        if _path_is_within(exe, install_dir):
            targets.append(proc)

    stopped_pids: list[int] = []
    for proc in targets:
        try:
            proc.terminate()
            stopped_pids.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    _, alive = psutil.wait_procs(targets, timeout=timeout_seconds)
    for proc in alive:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if alive:
        psutil.wait_procs(alive, timeout=5.0)
    return stopped_pids


def move_with_retry(
    src: Path,
    dst: Path,
    *,
    retries: int = 15,
    delay_seconds: float = 1.0,
) -> None:
    """Move a directory with retries to tolerate transient antivirus file locks."""
    last_error: OSError | None = None
    for attempt in range(retries):
        try:
            shutil.move(str(src), str(dst))
            return
        except OSError as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(delay_seconds)
    raise RuntimeError(f"Failed to move {src} to {dst} after {retries} attempts.") from last_error


def create_shortcuts(exe_path: Path) -> None:
    """Best-effort creation of Start Menu and Desktop shortcuts via WScript.Shell."""
    escaped_exe = str(exe_path).replace("'", "''")
    escaped_dir = str(exe_path.parent).replace("'", "''")
    script = (
        "$WshShell = New-Object -ComObject WScript.Shell; "
        "$targets = @("
        "  (Join-Path ([Environment]::GetFolderPath('Programs')) 'Siada.lnk'), "
        "  (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Siada.lnk')"
        "); "
        "foreach ($linkPath in $targets) { "
        "  $s = $WshShell.CreateShortcut($linkPath); "
        f"  $s.TargetPath = '{escaped_exe}'; "
        f"  $s.WorkingDirectory = '{escaped_dir}'; "
        f"  $s.IconLocation = '{escaped_exe},0'; "
        "  $s.Save(); "
        "}"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except OSError:
        pass


def install_archive(archive: Path) -> Path:
    """Extract, replace %LOCALAPPDATA%\\Programs\\Siada with rollback, and create shortcuts."""
    target = paths.windows_install_dir()
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix=".siada-app-stage-", dir=target.parent
    ) as stage_dir:
        stage = Path(stage_dir)
        _extract_safe_zip(archive, stage)
        staged_dir = _locate_extracted_app_dir(stage)

        if target.exists():
            stop_running_processes(target)

        backup = target.with_name(f"{target.name}.backup.{os.getpid()}")
        shutil.rmtree(backup, ignore_errors=True)
        had_existing = target.exists()
        if had_existing:
            move_with_retry(target, backup)
        try:
            move_with_retry(staged_dir, target)
        except Exception:
            if had_existing and backup.exists() and not target.exists():
                move_with_retry(backup, target)
            raise
        shutil.rmtree(backup, ignore_errors=True)

    create_shortcuts(target / "Siada.exe")
    return target
