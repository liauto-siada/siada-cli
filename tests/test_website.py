"""Check the published site without contacting GitHub."""

from pathlib import Path

import pytest

from scripts.build_website import build_website


def test_website_uses_release_and_preserves_installer_urls(tmp_path):
    output = tmp_path / "pages"
    build_website("v9.8.7", output)
    for name in ("index.html", "landing-i18n.js", "docs/index.html",
                 "docs/i18n-start.js", "docs/quickstart.html"):
        assert "9.8.7" in (output / name).read_text(encoding="utf-8")
    assert "siada-cli==9.8.7" in (output / "docs/quickstart.html").read_text(encoding="utf-8")
    for file in output.rglob("*"):
        if file.suffix in {".html", ".js"}:
            text = file.read_text(encoding="utf-8")
            assert "__CLI_VERSION__" not in text
            assert "siada-browser setup" not in text
    root = Path(__file__).resolve().parents[1]
    for suffix in ("sh", "ps1"):
        name = f"scripts/install-browser.{suffix}"
        assert (output / name).read_bytes() == (root / name).read_bytes()
    assert (output / ".nojekyll").is_file()
    assert not (output / "pyproject.toml").exists()


@pytest.mark.parametrize("tag", ["main", "1.2.3", "v1.2.3b1", "v1.2.3/other"])
def test_website_rejects_non_stable_tags(tag, tmp_path):
    with pytest.raises(ValueError):
        build_website(tag, tmp_path / "pages")