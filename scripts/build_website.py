"""Render the static site for a stable GitHub release."""

import argparse
from pathlib import Path
import re
import shutil


ROOT = Path(__file__).resolve().parents[1]


def build_website(tag: str, output: Path) -> None:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError(f"Expected a stable CLI tag, got {tag!r}")
    site = ROOT / "site"
    if output.resolve().is_relative_to(site):
        raise ValueError("Choose an output directory outside site/")
    shutil.copytree(site, output)
    for path in output.rglob("*"):
        if path.suffix in {".html", ".js"}:
            source = path.read_text(encoding="utf-8")
            if "__CLI_VERSION__" in source:
                path.write_text(source.replace("__CLI_VERSION__", tag[1:]), encoding="utf-8")

    # Older extensions link directly to the browser installer URLs; also publish the universal installer.
    scripts = output / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in (
        "install-browser.sh",
        "install-browser.ps1",
        "install-siada.sh",
        "install-siada.ps1",
    ):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build_website(args.tag, args.output)