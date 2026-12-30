"""Module entrypoint for ``python -m siada.desktop_app [--force] [--no-launch]``."""

from __future__ import annotations

import argparse
import sys
from urllib.error import HTTPError, URLError

from siada.desktop_app import release_install


def _print(msg: str = "") -> None:
    print(msg, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m siada.desktop_app",
        description="Download, verify, and install the Siada Desktop App matching this CLI version.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and reinstall even if the matching version is already installed.",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Install and verify the local service without launching the Desktop App.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        platform_tag = release_install.detect_platform()
    except release_install.UnsupportedPlatformError as exc:
        _print(f"Error: {exc}")
        return 1

    _print(f"==> Setting up Siada Desktop App ({platform_tag})...")
    try:
        result = release_install.install_release(
            force=args.force,
            launch=not args.no_launch,
        )
    except (OSError, RuntimeError, ValueError, URLError) as exc:
        cause: BaseException = exc
        while cause.__cause__ is not None:
            cause = cause.__cause__
        if isinstance(cause, HTTPError):
            _print(f"Desktop App download failed: HTTP {cause.code} ({cause.url})")
        else:
            _print(f"Desktop App setup failed: {exc}")
        return 1

    if result.skipped:
        _print(
            f"    Siada Desktop App v{result.version} ({result.platform}) "
            f"is already up to date at {result.install_path}."
        )
    else:
        _print(
            f"    Installed Siada Desktop App v{result.version} ({result.platform}) "
            f"to {result.install_path}."
        )
    if result.service_url:
        _print(f"    Local desktop service ready at {result.service_url}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
