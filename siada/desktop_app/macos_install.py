"""macOS Desktop App extraction, local ad-hoc re-signing, atomic install, and Voice sync."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
from typing import Iterator

from siada.desktop_app import paths

# Matches siada_app/entitlements.mac.plist so local re-signing preserves all runtime permissions.
MACOS_ENTITLEMENTS_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>com.apple.security.cs.allow-jit</key>
\t<true/>
\t<key>com.apple.security.cs.allow-unsigned-executable-memory</key>
\t<true/>
\t<key>com.apple.security.cs.disable-library-validation</key>
\t<true/>
\t<key>com.apple.security.device.audio-input</key>
\t<true/>
\t<key>com.apple.security.automation.apple-events</key>
\t<true/>
</dict>
</plist>
"""

_MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
)


def _run(
    argv: list[str],
    *,
    check: bool = True,
    capture_output: bool = True,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        check=check,
        capture_output=capture_output,
        text=True,
        timeout=timeout,
    )


def _is_macho_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
        return magic in _MACHO_MAGICS
    except OSError:
        return False


def is_adhoc_signed(bundle: Path) -> bool:
    """Return True when the macOS bundle is ad-hoc signed."""
    proc = _run(["codesign", "-dvvv", str(bundle)], check=False, timeout=30)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return "Signature=adhoc" in combined


def _read_bundle_identifier(bundle: Path) -> str | None:
    plist = bundle / "Contents" / "Info.plist"
    if not plist.is_file():
        return None
    proc = _run(
        ["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleIdentifier", str(plist)],
        check=False,
        timeout=15,
    )
    ident = proc.stdout.strip()
    return ident if proc.returncode == 0 and ident else None


def _read_codesign_identifier(target: Path) -> str | None:
    proc = _run(["codesign", "-dv", str(target)], check=False, timeout=15)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for line in combined.splitlines():
        if line.startswith("Identifier="):
            ident = line.partition("=")[2].strip()
            if ident:
                return ident
    return None


def _read_keychain_password(password_file: Path) -> str:
    if password_file.is_file():
        existing = password_file.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    password_file.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_hex(24)
    fd = os.open(str(password_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(generated + "\n")
    return generated


def _list_user_keychains() -> list[str]:
    proc = _run(["security", "list-keychains", "-d", "user"], check=True, timeout=15)
    keychains: list[str] = []
    for line in proc.stdout.splitlines():
        cleaned = line.strip().strip('"')
        if cleaned:
            keychains.append(cleaned)
    return keychains


def _has_identity(keychain: Path, identity: str) -> bool:
    proc = _run(
        ["security", "find-identity", "-v", "-p", "codesigning", str(keychain)],
        check=False,
        timeout=15,
    )
    return proc.returncode == 0 and f'"{identity}"' in (proc.stdout or "")


def _create_self_signed_identity(keychain: Path, password: str, identity: str) -> None:
    """Create a self-signed code-signing identity inside the user-owned keychain."""
    with tempfile.TemporaryDirectory(prefix="siada-cert-") as tmp_dir:
        tmp = Path(tmp_dir)
        key_file = tmp / "key.pem"
        cert_file = tmp / "cert.pem"
        p12_file = tmp / "identity.p12"
        ext_file = tmp / "ext.cnf"
        ext_file.write_text(
            "[req]\n"
            "distinguished_name=dn\n"
            "x509_extensions=v3_codesign\n"
            "prompt=no\n"
            "[dn]\n"
            f"CN={identity}\n"
            "[v3_codesign]\n"
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=codeSigning\n",
            encoding="utf-8",
        )
        _run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key_file),
                "-out", str(cert_file),
                "-days", "3650",
                "-nodes",
                "-config", str(ext_file),
            ],
            check=True,
            timeout=60,
        )
        # Try -legacy for OpenSSL 3 compatibility with macOS Security framework, then fall back.
        p12_cmd = [
            "openssl", "pkcs12", "-export",
            "-inkey", str(key_file),
            "-in", str(cert_file),
            "-out", str(p12_file),
            "-passout", f"pass:{password}",
        ]
        legacy_proc = _run([*p12_cmd, "-legacy"], check=False, timeout=30)
        if legacy_proc.returncode != 0:
            _run(p12_cmd, check=True, timeout=30)

        _run(
            [
                "security", "import", str(p12_file),
                "-k", str(keychain),
                "-P", password,
                "-T", "/usr/bin/codesign",
                "-T", "/usr/bin/security",
            ],
            check=True,
            timeout=30,
        )
        _run(
            [
                "security", "set-key-partition-list",
                "-S", "apple-tool:,apple:,codesign:",
                "-s", "-k", password, str(keychain),
            ],
            check=True,
            timeout=30,
        )


@contextlib.contextmanager
def _active_local_signing_keychain(identity: str) -> Iterator[Path]:
    """Ensure the user-owned signing keychain exists, is unlocked, and restored on exit."""
    keychain = paths.macos_keychain_path()
    password_file = keychain.with_name(".codesign-keychain-pass")
    keychain.parent.mkdir(parents=True, exist_ok=True)
    password = _read_keychain_password(password_file)

    if not keychain.is_file():
        _run(["security", "create-keychain", "-p", password, str(keychain)], check=True, timeout=15)
        _run(["security", "set-keychain-settings", str(keychain)], check=True, timeout=15)

    _run(["security", "unlock-keychain", "-p", password, str(keychain)], check=True, timeout=15)

    if not _has_identity(keychain, identity):
        _create_self_signed_identity(keychain, password, identity)

    original_keychains = _list_user_keychains()
    keychain_str = str(keychain)
    added = keychain_str not in original_keychains
    if added:
        _run(
            ["security", "list-keychains", "-d", "user", "-s", keychain_str, *original_keychains],
            check=True,
            timeout=15,
        )
    try:
        yield keychain
    finally:
        if added:
            _run(
                ["security", "list-keychains", "-d", "user", "-s", *original_keychains],
                check=False,
                timeout=15,
            )
        _run(["security", "lock-keychain", str(keychain)], check=False, timeout=15)


def _sign_target(
    target: Path,
    *,
    identity: str,
    keychain: Path,
    identifier: str | None = None,
    entitlements: Path | None = None,
) -> None:
    """Sign a single Mach-O or bundle using the self-signed identity (never hardened runtime)."""
    cmd = [
        "codesign", "--force",
        "--sign", identity,
        "--keychain", str(keychain),
        "--timestamp=none",
    ]
    if identifier:
        cmd.extend(["--identifier", identifier])
    if entitlements is not None:
        cmd.extend(["--entitlements", str(entitlements)])
    else:
        cmd.append("--preserve-metadata=entitlements")
    cmd.append(str(target))
    _run(cmd, check=True, timeout=120)


def _sign_macho_batch(files: list[Path], *, identity: str, keychain: Path) -> None:
    """Batch-sign Mach-O files (e.g. embedded Voice Python extensions) for speed."""
    batch_size = 64
    for start in range(0, len(files), batch_size):
        chunk = files[start : start + batch_size]
        _run(
            [
                "codesign", "--force",
                "--sign", identity,
                "--keychain", str(keychain),
                "--timestamp=none",
                *(str(item) for item in chunk),
            ],
            check=True,
            timeout=180,
        )


def _sign_nested_app(nested_app: Path, *, identity: str, keychain: Path) -> None:
    machos = [p for p in nested_app.rglob("*") if _is_macho_file(p)]
    # Sort deepest first so nested libraries are signed before enclosing binaries.
    machos.sort(key=lambda p: len(p.parts), reverse=True)
    if machos:
        _sign_macho_batch(machos, identity=identity, keychain=keychain)
    _sign_target(
        nested_app,
        identity=identity,
        keychain=keychain,
        identifier=_read_bundle_identifier(nested_app),
    )


def _sign_framework(framework: Path, *, identity: str, keychain: Path) -> None:
    for nested_app in sorted(
        framework.rglob("*.app"), key=lambda p: len(p.parts), reverse=True
    ):
        _sign_nested_app(nested_app, identity=identity, keychain=keychain)
    machos = [
        p for p in framework.rglob("*")
        if _is_macho_file(p) and not any(part.endswith(".app") for part in p.relative_to(framework).parts)
    ]
    machos.sort(key=lambda p: len(p.parts), reverse=True)
    if machos:
        _sign_macho_batch(machos, identity=identity, keychain=keychain)
    _sign_target(
        framework,
        identity=identity,
        keychain=keychain,
        identifier=_read_codesign_identifier(framework),
    )


def resign_adhoc_bundle(bundle: Path, *, identity: str = paths.MACOS_LOCAL_SIGN_CN) -> bool:
    """Re-sign an ad-hoc macOS app bundle with a stable local identity.

    Returns True when re-signed, or False when skipped (already signed by a real certificate).
    """
    if not is_adhoc_signed(bundle):
        return False

    with _active_local_signing_keychain(identity) as keychain, tempfile.TemporaryDirectory(
        prefix="siada-entitlements-"
    ) as tmp_dir:
        entitlements_file = Path(tmp_dir) / "entitlements.mac.plist"
        entitlements_file.write_text(MACOS_ENTITLEMENTS_PLIST, encoding="utf-8")

        contents = bundle / "Contents"
        frameworks_dir = contents / "Frameworks"
        if frameworks_dir.is_dir():
            for nested_app in sorted(
                frameworks_dir.glob("*.app"), key=lambda p: len(p.parts), reverse=True
            ):
                _sign_nested_app(nested_app, identity=identity, keychain=keychain)
            for framework in sorted(
                frameworks_dir.glob("*.framework"), key=lambda p: len(p.parts), reverse=True
            ):
                _sign_framework(framework, identity=identity, keychain=keychain)
            for dylib in sorted(frameworks_dir.glob("*.dylib")):
                if _is_macho_file(dylib):
                    _sign_target(dylib, identity=identity, keychain=keychain)

        helpers_dir = contents / "Helpers"
        if helpers_dir.is_dir():
            for helper in sorted(helpers_dir.iterdir()):
                if helper.suffix == ".app" and helper.is_dir():
                    _sign_nested_app(helper, identity=identity, keychain=keychain)
                elif _is_macho_file(helper):
                    _sign_target(
                        helper,
                        identity=identity,
                        keychain=keychain,
                        identifier=_read_codesign_identifier(helper),
                    )

        _sign_target(
            bundle,
            identity=identity,
            keychain=keychain,
            identifier=_read_bundle_identifier(bundle),
            entitlements=entitlements_file,
        )

    _run(["codesign", "--verify", "--deep", "--strict", str(bundle)], check=True, timeout=60)
    verify = _run(["codesign", "-dvvv", str(bundle)], check=True, timeout=30)
    combined = (verify.stdout or "") + "\n" + (verify.stderr or "")
    if f"Authority={identity}" not in combined:
        raise RuntimeError(
            f"Re-signed bundle authority verification failed (expected Authority={identity})."
        )
    return True


def quit_running_apps(timeout_seconds: float = 10.0) -> None:
    """Gracefully quit running Siada Desktop / Voice apps via JXA before replacing bundles."""
    for bundle_id in paths.MACOS_BUNDLE_IDS:
        script = (
            f'var app = Application("{bundle_id}"); '
            "if (app.running()) { app.quit(); }"
        )
        _run(["osascript", "-l", "JavaScript", "-e", script], check=False, timeout=15)

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        still_running = False
        for bundle_id in paths.MACOS_BUNDLE_IDS:
            check_script = f'Application("{bundle_id}").running()'
            proc = _run(
                ["osascript", "-l", "JavaScript", "-e", check_script],
                check=False,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip().lower() == "true":
                still_running = True
                break
        if not still_running:
            return
        time.sleep(0.3)


def materialize_voice_app(app_bundle: Path) -> Path | None:
    """Copy embedded Siada Voice.app to ~/Library/Application Support/Siada/Siada Voice.app."""
    embedded = app_bundle / "Contents" / "Helpers" / paths.MACOS_VOICE_BUNDLE_NAME
    if not embedded.is_dir():
        return None
    dest = paths.macos_voice_app_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".voice-stage-", dir=dest.parent) as stage_dir:
        staged = Path(stage_dir) / paths.MACOS_VOICE_BUNDLE_NAME
        _run(["ditto", str(embedded), str(staged)], check=True, timeout=120)
        backup = dest.with_name(dest.name + ".backup")
        shutil.rmtree(backup, ignore_errors=True)
        had_existing = dest.exists()
        if had_existing:
            dest.rename(backup)
        try:
            staged.rename(dest)
        except Exception:
            if had_existing and backup.exists() and not dest.exists():
                backup.rename(dest)
            raise
        shutil.rmtree(backup, ignore_errors=True)
    return dest


@contextlib.contextmanager
def _install_lock(target_dir: Path) -> Iterator[None]:
    """Acquire an exclusive flock in target_dir to serialize concurrent installs."""
    import fcntl

    target_dir.mkdir(parents=True, exist_ok=True)
    lock_file = target_dir / ".siada-install.lock"
    with lock_file.open("w", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _locate_extracted_app(stage: Path) -> Path:
    direct = stage / paths.MACOS_BUNDLE_NAME
    if direct.is_dir():
        return direct
    matches = sorted(stage.glob("*.app"))
    if len(matches) == 1 and matches[0].is_dir():
        return matches[0]
    raise RuntimeError(f"Extracted macOS archive does not contain {paths.MACOS_BUNDLE_NAME}.")


def install_archive(archive: Path) -> Path:
    """Extract, clear quarantine, re-sign if ad-hoc, and atomically install Siada.app."""
    target = paths.macos_install_target()
    target_dir = target.parent

    with _install_lock(target_dir), tempfile.TemporaryDirectory(
        prefix=".siada-app-stage-", dir=target_dir
    ) as stage_dir:
        stage = Path(stage_dir)
        _run(["ditto", "-x", "-k", str(archive), str(stage)], check=True, timeout=180)
        staged_app = _locate_extracted_app(stage)
        _run(["xattr", "-dr", "com.apple.quarantine", str(staged_app)], check=False, timeout=30)
        resign_adhoc_bundle(staged_app)
        quit_running_apps()

        backup = target.with_name(f"{target.name}.backup.{os.getpid()}")
        shutil.rmtree(backup, ignore_errors=True)
        had_existing = target.exists()
        if had_existing:
            target.rename(backup)
        try:
            staged_app.rename(target)
        except Exception:
            if had_existing and backup.exists() and not target.exists():
                backup.rename(target)
            raise
        shutil.rmtree(backup, ignore_errors=True)

        alternate = paths.macos_alternate_target(target)
        if alternate is not None and alternate.exists():
            shutil.rmtree(alternate, ignore_errors=True)

        materialize_voice_app(target)
    return target
