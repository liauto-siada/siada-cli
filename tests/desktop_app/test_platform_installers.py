"""Unit tests for macOS and Windows Desktop App installers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch
import zipfile

import pytest

from siada.desktop_app import macos_install, paths, windows_install


class TestMacosInstall:
    def test_resign_skips_non_adhoc_bundle(self, tmp_path, monkeypatch):
        bundle = tmp_path / "Siada.app"
        bundle.mkdir()
        monkeypatch.setattr(macos_install, "is_adhoc_signed", lambda _b: False)

        with patch.object(macos_install, "_active_local_signing_keychain") as kc_mock:
            assert macos_install.resign_adhoc_bundle(bundle) is False
            kc_mock.assert_not_called()

    def test_install_archive_replaces_and_materializes_voice(self, tmp_path, monkeypatch):
        apps_dir = tmp_path / "Applications"
        apps_dir.mkdir()
        existing = apps_dir / "Siada.app"
        (existing / "Contents").mkdir(parents=True)
        (existing / "Contents" / "marker.txt").write_text("old", encoding="utf-8")

        app_support = tmp_path / "AppSupport"
        monkeypatch.setenv("SIADA_APP_INSTALL_DIR", str(apps_dir))
        monkeypatch.setattr(paths, "macos_app_support_dir", lambda: app_support)
        monkeypatch.setattr(macos_install, "resign_adhoc_bundle", lambda _b: False)
        monkeypatch.setattr(macos_install, "quit_running_apps", lambda: None)

        def fake_run(argv, **_kwargs):
            if argv[0] == "ditto" and argv[1] == "-x":
                stage = Path(argv[4])
                app = stage / "Siada.app"
                (app / "Contents" / "Helpers" / "Siada Voice.app" / "Contents").mkdir(parents=True)
                (app / "Contents" / "Info.plist").write_text("new", encoding="utf-8")
                (app / "Contents" / "Helpers" / "Siada Voice.app" / "Contents" / "Info.plist").write_text(
                    "voice", encoding="utf-8"
                )
            elif argv[0] == "ditto" and len(argv) == 3:
                src, dst = Path(argv[1]), Path(argv[2])
                (dst / "Contents").mkdir(parents=True, exist_ok=True)
                (dst / "Contents" / "Info.plist").write_text(
                    (src / "Contents" / "Info.plist").read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(macos_install, "_run", fake_run)

        archive = tmp_path / "siada-desktop.zip"
        archive.write_bytes(b"placeholder")
        installed = macos_install.install_archive(archive)

        assert installed == existing
        assert (existing / "Contents" / "Info.plist").read_text(encoding="utf-8") == "new"
        assert not (existing / "Contents" / "marker.txt").exists()
        voice_dest = app_support / "Siada Voice.app" / "Contents" / "Info.plist"
        assert voice_dest.read_text(encoding="utf-8") == "voice"

    def test_install_archive_rolls_back_on_swap_error(self, tmp_path, monkeypatch):
        apps_dir = tmp_path / "Applications"
        apps_dir.mkdir()
        existing = apps_dir / "Siada.app"
        (existing / "Contents").mkdir(parents=True)
        (existing / "Contents" / "marker.txt").write_text("keep-me", encoding="utf-8")

        monkeypatch.setenv("SIADA_APP_INSTALL_DIR", str(apps_dir))
        monkeypatch.setattr(macos_install, "resign_adhoc_bundle", lambda _b: False)
        monkeypatch.setattr(macos_install, "quit_running_apps", lambda: None)

        def fake_run(argv, **_kwargs):
            if argv[0] == "ditto" and argv[1] == "-x":
                stage = Path(argv[4])
                (stage / "Siada.app" / "Contents").mkdir(parents=True)
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(macos_install, "_run", fake_run)

        original_rename = Path.rename

        def failing_rename(self: Path, target: Path):
            if self.parent.name.startswith(".siada-app-stage-") and target == existing:
                raise OSError("simulated swap failure")
            return original_rename(self, target)

        monkeypatch.setattr(Path, "rename", failing_rename)

        archive = tmp_path / "siada-desktop.zip"
        archive.write_bytes(b"placeholder")
        with pytest.raises(OSError, match="simulated swap failure"):
            macos_install.install_archive(archive)

        assert (existing / "Contents" / "marker.txt").read_text(encoding="utf-8") == "keep-me"


class TestWindowsInstall:
    @staticmethod
    def _make_zip(path: Path, entries: dict[str, bytes]) -> None:
        with zipfile.ZipFile(path, "w") as zf:
            for name, content in entries.items():
                zf.writestr(name, content)

    def test_extract_rejects_path_traversal(self, tmp_path):
        bad_zip = tmp_path / "bad.zip"
        self._make_zip(bad_zip, {"../escape.exe": b"evil"})
        with pytest.raises(RuntimeError, match="Unsafe archive member"):
            windows_install._extract_safe_zip(bad_zip, tmp_path / "out")

    def test_stop_running_processes_only_targets_install_dir(self, tmp_path, monkeypatch):
        install_dir = tmp_path / "Programs" / "Siada"
        install_dir.mkdir(parents=True)

        inside = MagicMock()
        inside.pid = 101
        inside.info = {"pid": 101, "exe": str(install_dir / "Siada.exe")}

        outside = MagicMock()
        outside.pid = 202
        outside.info = {"pid": 202, "exe": str(tmp_path / "OtherApp" / "Siada.exe")}

        monkeypatch.setattr(windows_install.psutil, "process_iter", lambda _attrs: [inside, outside])
        monkeypatch.setattr(windows_install.psutil, "wait_procs", lambda procs, timeout: (procs, []))

        stopped = windows_install.stop_running_processes(install_dir)
        assert stopped == [101]
        inside.terminate.assert_called_once()
        outside.terminate.assert_not_called()

    def test_move_with_retry_recovers_after_transient_lock(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "Siada.exe").write_bytes(b"bin")
        dst = tmp_path / "dst"

        attempts = {"count": 0}
        real_move = windows_install.shutil.move

        def flaky_move(a, b):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise PermissionError("antivirus lock")
            return real_move(a, b)

        monkeypatch.setattr(windows_install.shutil, "move", flaky_move)
        monkeypatch.setattr(windows_install.time, "sleep", lambda _s: None)

        windows_install.move_with_retry(src, dst, retries=5, delay_seconds=0.01)
        assert attempts["count"] == 3
        assert (dst / "Siada.exe").is_file()

    def test_install_archive_replaces_and_rolls_back_on_failure(self, tmp_path, monkeypatch):
        target = tmp_path / "Programs" / "Siada"
        target.mkdir(parents=True)
        (target / "Siada.exe").write_bytes(b"old-exe")

        monkeypatch.setenv("SIADA_APP_INSTALL_DIR", str(target))
        monkeypatch.setattr(windows_install, "stop_running_processes", lambda _d: [])
        monkeypatch.setattr(windows_install, "create_shortcuts", lambda _p: None)

        archive = tmp_path / "siada-desktop-1.7.52-windows-x64.zip"
        self._make_zip(archive, {"Siada/Siada.exe": b"new-exe"})

        # First test rollback when the second move (staged -> target) fails.
        real_move = windows_install.move_with_retry
        calls = {"n": 0}

        def fail_second_move(src: Path, dst: Path, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("disk lock")
            return real_move(src, dst, **kw)

        monkeypatch.setattr(windows_install, "move_with_retry", fail_second_move)
        with pytest.raises(RuntimeError, match="disk lock"):
            windows_install.install_archive(archive)
        assert (target / "Siada.exe").read_bytes() == b"old-exe"

        # Now let normal swap succeed.
        monkeypatch.setattr(windows_install, "move_with_retry", real_move)
        installed = windows_install.install_archive(archive)
        assert installed == target
        assert (target / "Siada.exe").read_bytes() == b"new-exe"
