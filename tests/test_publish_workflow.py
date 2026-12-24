"""Exercise the actual release shell steps with a local GitHub CLI double."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest
from ruamel.yaml import YAML


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = YAML(typ="safe").load(ROOT / ".github/workflows/publish.yml")
JOBS = WORKFLOW["jobs"]


def test_only_production_can_release_and_only_stable_can_deploy():
    assert JOBS["release"]["needs"] == ["build", "publish"]
    assert JOBS["release"]["if"] == "${{ !inputs.test }}"
    assert JOBS["website"]["uses"] == "./.github/workflows/pages.yml"
    assert "release" in JOBS["website"]["needs"]
    assert "needs.build.outputs.stable == 'true'" in JOBS["website"]["if"]
    uploads = [step for step in JOBS["publish"]["steps"] if "packages-dir" in step.get("with", {})]
    assert [(step["if"], step["with"].get("repository-url")) for step in uploads] == [
        ("inputs.test", "https://test.pypi.org/legacy/"),
        ("${{ !inputs.test }}", None),
    ]


@pytest.mark.skipif(not shutil.which("bash"), reason="Requires Bash")
@pytest.mark.parametrize(("ref", "tag", "valid"), [
    ("main", "v1.7.43", True),
    ("test", "v1.7.43", False),
    ("main", "v1.7.43rc2", True),
    ("main", "v1.7", False),
    ("main", "main", False),
    ("main", "v1.7.43; exit 0", False),
])
def test_dispatch_inputs(ref, tag, valid):
    result = subprocess.run(
        ["bash", "-ec", JOBS["build"]["steps"][0]["run"]],
        env={"PATH": os.environ["PATH"], "GITHUB_REF": f"refs/heads/{ref}", "TAG": tag},
    )
    assert (result.returncode == 0) == valid


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="Requires Bash and jq")
@pytest.mark.parametrize(("tag", "existing", "expected"), [
    ("v2.0.0", "", "--latest "),
    ("v1.0.0", "", "--latest=false --generate-notes"),
    ("v2.0.0rc1", "", "--prerelease --latest=false"),
    ("v2.0.0", '{"isDraft":false,"isPrerelease":false}', "Keeping existing release"),
    ("v2.0.0", '{"isDraft":true,"isPrerelease":false}', None),
])
def test_release_metadata_and_retry(tmp_path, tag, existing, expected):
    mock = r"""
gh() {
  case "$1 $2" in
    "api "*/commits/*) echo "$SHA" ;;
    "api "*/releases/latest) echo v1.9.0 ;;
    "release view") [[ -n "$EXISTING" ]] && echo "$EXISTING" ;;
    "release create") echo "$*"; cat ;;
    *) return 2 ;;
  esac
}
"""
    result = subprocess.run(
        ["bash", "-ec", mock + JOBS["release"]["steps"][0]["run"]],
        cwd=tmp_path, text=True, capture_output=True,
        env={"PATH": os.environ["PATH"], "GH_REPO": "example/cli", "RUNNER_TEMP": str(tmp_path),
             "TAG": tag, "SHA": "synthetic", "STABLE": "false" if "rc" in tag else "true",
             "EXISTING": existing, "NOTES": "" if tag == "v1.0.0" else "Support `diff` and $(echo example)"},
    )
    if expected is None:
        assert result.returncode != 0
        assert "release create" not in result.stdout
        return
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    if existing:
        assert "release create" not in result.stdout
    else:
        assert f"release create {tag} --verify-tag" in result.stdout
        assert f"pip install siada-cli=={tag[1:]}" in result.stdout
        if tag != "v1.0.0":
            assert "Support `diff` and $(echo example)" in result.stdout