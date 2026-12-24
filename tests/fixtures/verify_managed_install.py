"""Verify the installed implementation and bundle without importing the checkout."""

import argparse
import hashlib
from pathlib import Path
import subprocess

import siada

parser = argparse.ArgumentParser()
parser.add_argument("checkout", type=Path)
parser.add_argument("site_packages", type=Path)
arguments = parser.parse_args()
package = Path(siada.__file__).resolve()
assert package.is_relative_to(arguments.site_packages.resolve()), package
files = subprocess.run(
    ["git", "ls-files", "--modified", "--others", "--exclude-standard", "siada/"],
    cwd=arguments.checkout, text=True, capture_output=True, check=True,
).stdout.splitlines()
files.extend(subprocess.run(
    ["git", "diff", "HEAD", "--name-only", "--", "siada/"],
    cwd=arguments.checkout, text=True, capture_output=True, check=True,
).stdout.splitlines())
checked = 0
for name in set(files):
    if not name.endswith(".py"):
        continue
    original = arguments.checkout / name
    installed = arguments.site_packages / name
    assert installed.is_file(), f"Missing installed module: {name}"
    assert original.read_bytes() == installed.read_bytes(), f"Stale installed module: {name}"
    checked += 1
bundle = arguments.site_packages / "siada_cli_ui/bundle/siada-ui.js"
original_bundle = arguments.checkout / "siada_cli_ui/bundle/siada-ui.js"
assert bundle.read_bytes() == original_bundle.read_bytes(), "Stale installed UI bundle"
print(f"INSTALL INTEGRITY PASS: {checked} Python modules; version={siada.__version__}")
print(f"BUNDLE SHA256: {hashlib.sha256(bundle.read_bytes()).hexdigest()}")