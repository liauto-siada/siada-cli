"""Unit tests for siada.desktop_app.release_install."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from siada.desktop_app import release_install


class TestDetectPlatform:
    def test_macos_arm64(self, monkeypatch):
        monkeypatch.setattr(release_install.sys, "platform", "darwin")
        monkeypatch.setattr(release_install.platform, "machine", lambda: "arm64")
        assert release_install.detect_platform() == "macos-arm64"

    def test_macos_x64_native(self, monkeypatch):
        monkeypatch.setattr(release_install.sys, "platform", "darwin")
        monkeypatch.setattr(release_install.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(release_install, "_is_macos_rosetta", lambda: False)
        assert release_install.detect_platform() == "macos-x64"

    def test_macos_x64_under_rosetta_returns_arm64(self, monkeypatch):
        monkeypatch.setattr(release_install.sys, "platform", "darwin")
        monkeypatch.setattr(release_install.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(release_install, "_is_macos_rosetta", lambda: True)
        assert release_install.detect_platform() == "macos-arm64"

    def test_windows_x64(self, monkeypatch):
        monkeypatch.setattr(release_install.sys, "platform", "win32")
        monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
        assert release_install.detect_platform() == "windows-x64"

    def test_linux_unsupported(self, monkeypatch):
        monkeypatch.setattr(release_install.sys, "platform", "linux")
        with pytest.raises(release_install.UnsupportedPlatformError, match="macOS and Windows"):
            release_install.detect_platform()


class TestValidateManifest:
    @staticmethod
    def _valid_manifest(version: str = "1.7.52", platform_tag: str = "macos-arm64", sha: str = "a" * 64) -> dict:
        return {
            "schema_version": 1,
            "version": version,
            "electron_version": "44.9.3",
            "platforms": {
                platform_tag: {
                    "filename": f"siada-desktop-{version}-{platform_tag}.zip",
                    "sha256": sha,
                }
            },
        }

    def test_valid_manifest_accepts_stable_and_prerelease(self):
        for ver in ("1.7.52", "1.7.52rc1"):
            sha = "A" * 64
            manifest = self._valid_manifest(version=ver, sha=sha)
            filename, digest = release_install.validate_manifest(manifest, ver, "macos-arm64")
            assert filename == f"siada-desktop-{ver}-macos-arm64.zip"
            assert digest == "a" * 64

    def test_rejects_wrong_schema_or_version(self):
        manifest = self._valid_manifest(version="1.7.51")
        with pytest.raises(RuntimeError, match="schema or CLI version"):
            release_install.validate_manifest(manifest, "1.7.52", "macos-arm64")

        bad_schema = self._valid_manifest()
        bad_schema["schema_version"] = 2
        with pytest.raises(RuntimeError, match="schema or CLI version"):
            release_install.validate_manifest(bad_schema, "1.7.52", "macos-arm64")

    def test_rejects_missing_platform_or_bad_filename_or_sha(self):
        manifest = self._valid_manifest(platform_tag="macos-arm64")
        with pytest.raises(RuntimeError, match="No Desktop App package"):
            release_install.validate_manifest(manifest, "1.7.52", "windows-x64")

        bad_name = self._valid_manifest()
        bad_name["platforms"]["macos-arm64"]["filename"] = "../evil.zip"
        with pytest.raises(RuntimeError, match="Invalid Desktop App artifact"):
            release_install.validate_manifest(bad_name, "1.7.52", "macos-arm64")

        bad_sha = self._valid_manifest(sha="not-a-sha")
        with pytest.raises(RuntimeError, match="Invalid Desktop App artifact"):
            release_install.validate_manifest(bad_sha, "1.7.52", "macos-arm64")


class TestInstallReleaseIdempotency:
    def test_install_release_verifies_hash_writes_state_and_skips_repeat(self, tmp_path, monkeypatch):
        state_dir = tmp_path / "state"
        app_bundle = tmp_path / "Applications" / "Siada.app"
        monkeypatch.setenv("SIADA_DESKTOP_STATE_DIR", str(state_dir))
        monkeypatch.setattr(release_install, "detect_platform", lambda: "macos-arm64")
        monkeypatch.setattr(release_install, "package_version", lambda _name: "1.7.52rc1")

        archive_bytes = b"fake-desktop-zip-payload"
        archive_sha = hashlib.sha256(archive_bytes).hexdigest()
        manifest = {
            "schema_version": 1,
            "version": "1.7.52rc1",
            "electron_version": "44.9.3",
            "platforms": {
                "macos-arm64": {
                    "filename": "siada-desktop-1.7.52rc1-macos-arm64.zip",
                    "sha256": archive_sha,
                }
            },
        }

        download_calls: list[str] = []

        def fake_fetch(url: str, **_kwargs) -> str:
            assert url == f"{release_install.RELEASE_BASE}/v1.7.52rc1/app-manifest.json"
            return json.dumps(manifest)

        def fake_download(url: str, dest: Path, **_kwargs) -> None:
            download_calls.append(url)
            dest.write_bytes(archive_bytes)

        def fake_install_platform(_archive: Path, _tag: str) -> Path:
            (app_bundle / "Contents").mkdir(parents=True, exist_ok=True)
            (app_bundle / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
            return app_bundle

        monkeypatch.setattr(release_install, "_fetch_text", fake_fetch)
        monkeypatch.setattr(release_install, "_download_file", fake_download)
        monkeypatch.setattr(release_install, "_install_platform_archive", fake_install_platform)
        monkeypatch.setattr(
            release_install.service,
            "activate_and_launch",
            lambda path, launch=True: "http://127.0.0.1:19876",
        )

        # First install downloads and installs.
        first = release_install.install_release(force=False, launch=False)
        assert first.skipped is False
        assert first.version == "1.7.52rc1"
        assert first.install_path == app_bundle
        assert len(download_calls) == 1

        # Second install sees matching installed.json + intact bundle and skips download.
        second = release_install.install_release(force=False, launch=False)
        assert second.skipped is True
        assert second.install_path == app_bundle
        assert len(download_calls) == 1

        # Force reinstall bypasses skip and downloads again.
        forced = release_install.install_release(force=True, launch=False)
        assert forced.skipped is False
        assert len(download_calls) == 2

    def test_sha256_mismatch_aborts_before_install(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SIADA_DESKTOP_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(release_install, "detect_platform", lambda: "windows-x64")
        monkeypatch.setattr(release_install, "package_version", lambda _name: "1.7.52")

        manifest = {
            "schema_version": 1,
            "version": "1.7.52",
            "electron_version": "44.9.3",
            "platforms": {
                "windows-x64": {
                    "filename": "siada-desktop-1.7.52-windows-x64.zip",
                    "sha256": "0" * 64,
                }
            },
        }
        monkeypatch.setattr(release_install, "_fetch_text", lambda _url, **_kw: json.dumps(manifest))
        monkeypatch.setattr(
            release_install,
            "_download_file",
            lambda _url, dest, **_kw: dest.write_bytes(b"corrupted"),
        )

        with patch.object(release_install, "_install_platform_archive") as install_mock:
            with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
                release_install.install_release()
            install_mock.assert_not_called()

    def test_rejects_dev_version(self, monkeypatch):
        monkeypatch.setattr(release_install, "package_version", lambda _name: "1.7.52.dev1")
        with pytest.raises(RuntimeError, match="Unsupported CLI version"):
            release_install.installed_cli_version()
