"""Download, verify, and install the Siada Desktop App matching this CLI version."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

from siada.desktop_app import paths, service

RELEASE_BASE = "https://github.com/liauto-siada/siada-cli/releases/download"
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class UnsupportedPlatformError(RuntimeError):
    """Raised when Desktop App installation is invoked on an unsupported OS/arch."""


@dataclass(frozen=True)
class InstallResult:
    """Outcome of a Desktop App setup run."""

    version: str
    platform: str
    install_path: Path
    sha256: str
    skipped: bool
    service_url: str | None = None


def _is_macos_rosetta() -> bool:
    """Return True when running x86_64 Python under Rosetta on Apple Silicon."""
    try:
        proc = subprocess.run(
            ["sysctl", "-n", "sysctl.proc_translated"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "1"
    except OSError:
        return False


def detect_platform() -> str:
    """Return the Desktop App platform tag or raise UnsupportedPlatformError."""
    if sys.platform == "darwin":
        machine = platform.machine().lower()
        if machine in ("arm64", "aarch64"):
            return "macos-arm64"
        if machine in ("x86_64", "amd64"):
            return "macos-arm64" if _is_macos_rosetta() else "macos-x64"
        raise UnsupportedPlatformError(
            f"Unsupported macOS architecture for Siada Desktop App: {machine}"
        )

    if sys.platform.startswith("win"):
        raw_arch = (
            os.environ.get("PROCESSOR_ARCHITEW6432")
            or os.environ.get("PROCESSOR_ARCHITECTURE")
            or platform.machine()
            or ""
        ).lower()
        if raw_arch in ("amd64", "x86_64", "x64"):
            return "windows-x64"
        raise UnsupportedPlatformError(
            f"Unsupported Windows architecture for Siada Desktop App: {raw_arch or 'unknown'}"
        )

    raise UnsupportedPlatformError(
        "Siada Desktop App is currently supported only on macOS and Windows."
    )


def installed_cli_version() -> str:
    """Return the installed siada-cli package version and validate its release format."""
    try:
        ver = package_version("siada-cli")
    except PackageNotFoundError as exc:
        raise RuntimeError(
            "siada-cli package metadata was not found; install siada-cli first."
        ) from exc
    if not _VERSION_RE.fullmatch(ver):
        raise RuntimeError(
            f"Unsupported CLI version {ver!r} for Desktop App release installation."
        )
    return ver


def validate_manifest(manifest: object, version: str, platform_tag: str) -> tuple[str, str]:
    """Validate app-manifest.json and return (filename, normalized_sha256)."""
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 1
        or manifest.get("version") != version
    ):
        raise RuntimeError("Desktop App manifest schema or CLI version mismatch.")
    platforms = manifest.get("platforms")
    entry = platforms.get(platform_tag) if isinstance(platforms, dict) else None
    if not isinstance(entry, dict):
        raise RuntimeError(
            f"No Desktop App package available for platform {platform_tag}."
        )
    expected_filename = f"siada-desktop-{version}-{platform_tag}.zip"
    filename = entry.get("filename")
    digest = entry.get("sha256")
    if (
        filename != expected_filename
        or not isinstance(digest, str)
        or not _SHA256_RE.fullmatch(digest)
    ):
        raise RuntimeError("Invalid Desktop App artifact filename or SHA-256 in manifest.")
    return filename, digest.lower()


def read_installed_metadata() -> dict | None:
    """Read local installed.json metadata if present and valid."""
    meta_path = paths.installed_manifest_path()
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_installed_metadata(metadata: dict) -> None:
    """Atomically write installed.json into the desktop state directory."""
    meta_path = paths.installed_manifest_path()
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = meta_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(meta_path)


def install_target_exists(install_path: str | Path | None, platform_tag: str | None) -> bool:
    """Check whether the recorded installed Desktop App binary still exists on disk."""
    if not install_path or not platform_tag:
        return False
    target = Path(install_path)
    if platform_tag.startswith("macos-"):
        return (target / "Contents" / "Info.plist").is_file()
    if platform_tag.startswith("windows-"):
        exe = target if target.name.lower().endswith(".exe") else target / "Siada.exe"
        return exe.is_file()
    return False


def is_up_to_date(
    record: dict | None,
    *,
    version: str,
    platform_tag: str,
    sha256: str,
) -> Path | None:
    """Return the existing install path if local installation matches version and SHA-256."""
    if not isinstance(record, dict):
        return None
    if (
        record.get("version") != version
        or record.get("platform") != platform_tag
        or str(record.get("sha256", "")).lower() != sha256.lower()
    ):
        return None
    install_path = record.get("install_path")
    if not install_target_exists(install_path, platform_tag):
        return None
    return Path(install_path)


def _fetch_text(url: str, *, retries: int = 3, timeout: int = 30) -> str:
    last_error: BaseException | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "siada-app-installer"})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read().decode("utf-8")
        except Exception as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(min(2**attempt, 8))
    raise RuntimeError(f"Failed to fetch {url}") from last_error


def _download_file(url: str, dest: Path, *, retries: int = 3, timeout: int = 120) -> None:
    last_error: BaseException | None = None
    for attempt in range(retries):
        try:
            dest.unlink(missing_ok=True)
            req = urllib.request.Request(url, headers={"User-Agent": "siada-app-installer"})
            with urllib.request.urlopen(req, timeout=timeout) as response, dest.open("wb") as out:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            return
        except Exception as exc:
            dest.unlink(missing_ok=True)
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(min(2**attempt, 8))
    raise RuntimeError(f"Failed to download {url}") from last_error


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _install_platform_archive(archive: Path, platform_tag: str) -> Path:
    if platform_tag.startswith("macos-"):
        from siada.desktop_app import macos_install

        return macos_install.install_archive(archive)
    if platform_tag.startswith("windows-"):
        from siada.desktop_app import windows_install

        return windows_install.install_archive(archive)
    raise UnsupportedPlatformError(f"Unsupported Desktop App platform: {platform_tag}")


def install_release(*, force: bool = False, launch: bool = True) -> InstallResult:
    """Download, verify, install, and activate the Desktop App for the current CLI version."""
    platform_tag = detect_platform()
    version = installed_cli_version()
    base = f"{RELEASE_BASE}/v{version}"

    manifest = json.loads(_fetch_text(f"{base}/app-manifest.json"))
    filename, expected_sha256 = validate_manifest(manifest, version, platform_tag)

    if not force:
        existing_path = is_up_to_date(
            read_installed_metadata(),
            version=version,
            platform_tag=platform_tag,
            sha256=expected_sha256,
        )
        if existing_path is not None:
            service_url = service.activate_and_launch(existing_path, launch=launch)
            return InstallResult(
                version=version,
                platform=platform_tag,
                install_path=existing_path,
                sha256=expected_sha256,
                skipped=True,
                service_url=service_url,
            )

    state_dir = paths.desktop_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".app-download-", dir=state_dir, ignore_cleanup_errors=True
    ) as temp_dir:
        archive = Path(temp_dir) / filename
        _download_file(f"{base}/{filename}", archive)
        actual_sha256 = _sha256_file(archive)
        if actual_sha256 != expected_sha256:
            raise RuntimeError(
                f"Desktop App package SHA-256 mismatch: expected {expected_sha256}, got {actual_sha256}."
            )
        install_path = _install_platform_archive(archive, platform_tag)

    write_installed_metadata(
        {
            "version": version,
            "platform": platform_tag,
            "filename": filename,
            "sha256": expected_sha256,
            "install_path": str(install_path),
        }
    )
    service_url = service.activate_and_launch(install_path, launch=launch)
    return InstallResult(
        version=version,
        platform=platform_tag,
        install_path=install_path,
        sha256=expected_sha256,
        skipped=False,
        service_url=service_url,
    )
