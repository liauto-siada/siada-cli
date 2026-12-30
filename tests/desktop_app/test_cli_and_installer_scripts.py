"""Tests for CLI wiring, service activation, universal installer scripts, and Pages build."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
from unittest.mock import MagicMock

import yaml

from siada.desktop_app import __main__ as app_main
from siada.desktop_app import release_install, service

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestCliAndServiceWiring:
    def test_module_entrypoint_forwards_flags(self, tmp_path, monkeypatch):
        calls: list[tuple[bool, bool]] = []

        def fake_install(*, force: bool = False, launch: bool = True):
            calls.append((force, launch))
            return release_install.InstallResult(
                version="1.7.52",
                platform="macos-arm64",
                install_path=tmp_path / "Siada.app",
                sha256="a" * 64,
                skipped=False,
                service_url="http://127.0.0.1:18080",
            )

        monkeypatch.setattr(release_install, "detect_platform", lambda: "macos-arm64")
        monkeypatch.setattr(release_install, "install_release", fake_install)
        assert app_main.main(["--force", "--no-launch"]) == 0
        assert calls == [(True, False)]

    def test_module_entrypoint_errors_cleanly_on_linux(self, monkeypatch, capsys):
        monkeypatch.setattr(
            release_install,
            "detect_platform",
            lambda: (_ for _ in ()).throw(
                release_install.UnsupportedPlatformError(
                    "Siada Desktop App is currently supported only on macOS and Windows."
                )
            ),
        )
        code = app_main.main([])
        assert code == 1
        assert "macOS and Windows" in capsys.readouterr().out

    def test_service_activate_and_launch(self, tmp_path, monkeypatch):
        cli_path = tmp_path / "siada-cli"
        cli_path.write_text("#!/bin/sh\n", encoding="utf-8")
        app_path = tmp_path / "Siada.app"
        app_path.mkdir()

        updated = {"called": False}

        def fake_update_conf(mutator):
            data: dict = {}
            assert mutator(data) is True
            assert data == {"client": {"enabled": True}}
            assert mutator(data) is False
            updated["called"] = True
            return True

        run_calls: list[list[str]] = []

        def fake_run(argv, **_kwargs):
            run_calls.append(argv)
            if "--web-url" in argv:
                return MagicMock(returncode=0, stdout="http://127.0.0.1:18080\n")
            return MagicMock(returncode=0, stdout="")

        monkeypatch.setattr(service, "update_conf", fake_update_conf)
        monkeypatch.setattr(service.subprocess, "run", fake_run)
        monkeypatch.setattr(service.sys, "platform", "darwin")

        url = service.activate_and_launch(app_path, launch=True, cli_executable=cli_path)
        assert updated["called"] is True
        assert url == "http://127.0.0.1:18080"
        assert run_calls[0] == [str(cli_path), "--restart-daemon"]
        assert run_calls[1] == [str(cli_path), "--web-url"]
        assert run_calls[2][0] == "open"


class TestUniversalShellInstaller:
    """Exercise scripts/install-siada.sh with offline stub binaries."""

    @staticmethod
    def _write_exec(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _make_harness(
        self,
        tmp_path: Path,
        *,
        fake_os: str = "Darwin",
        installed_version: str = "",
        pypi_latest: str = "1.7.52",
        test_pypi_wheel: str = "https://test-files.pythonhosted.org/siada_cli-1.7.52rc1-py3-none-any.whl",
        create_existing_bins: bool = False,
    ) -> tuple[dict[str, str], Path]:
        bin_dir = tmp_path / "stub-bin"
        tool_bin = tmp_path / "tool-bin"
        tool_dir = tmp_path / "tool-dir"
        tool_py = tool_dir / "siada-cli" / "bin" / "python"
        bin_dir.mkdir()
        tool_bin.mkdir()
        tool_dir.mkdir()
        log_file = tmp_path / "invocations.log"

        self._write_exec(bin_dir / "uname", f"#!/bin/sh\necho {fake_os}\n")

        self._write_exec(
            bin_dir / "curl",
            f"""#!/bin/sh
case "$*" in
  *pypi.org/pypi/siada-cli/json*)
    printf '{{"info":{{"version":"{pypi_latest}"}}}}'
    ;;
  *test.pypi.org/pypi/siada-cli/*)
    printf '{{"urls":[{{"filename":"siada_cli-1.7.52rc1-py3-none-any.whl","url":"{test_pypi_wheel}"}}]}}'
    ;;
  *)
    exit 1
    ;;
esac
""",
        )

        # Stub siada-cli tool python and siada-browser created either upfront or on `uv tool install`.
        py_stub = f"#!/bin/sh\necho \"tool-python $*\" >> \"{log_file}\"\n"
        browser_stub = f"#!/bin/sh\necho \"siada-browser $*\" >> \"{log_file}\"\n"
        cli_stub = "#!/bin/sh\nexit 0\n"

        if create_existing_bins:
            tool_py.parent.mkdir(parents=True, exist_ok=True)
            self._write_exec(tool_py, py_stub)
            self._write_exec(tool_bin / "siada-cli", cli_stub)
            self._write_exec(tool_bin / "siada-browser", browser_stub)

        tool_list_output = f"siada-cli v{installed_version}\n- siada-cli\n" if installed_version else ""
        self._write_exec(
            bin_dir / "uv",
            f"""#!/bin/sh
echo "uv $*" >> "{log_file}"
case "$1 $2 $3" in
  "tool dir --bin")
    echo "{tool_bin}"
    ;;
  "tool dir ")
    echo "{tool_dir}"
    ;;
  "tool list "*)
    printf '%b' '{tool_list_output}'
    ;;
  "tool install "*)
    mkdir -p "{tool_py.parent}"
    cat <<'EOF' > "{tool_py}"
#!/bin/sh
echo "tool-python $*" >> "{log_file}"
EOF
    cat <<'EOF' > "{tool_bin}/siada-cli"
#!/bin/sh
exit 0
EOF
    cat <<'EOF' > "{tool_bin}/siada-browser"
#!/bin/sh
echo "siada-browser $*" >> "{log_file}"
EOF
    chmod +x "{tool_py}" "{tool_bin}/siada-cli" "{tool_bin}/siada-browser"
    ;;
  "tool update-shell"*|"tool upgrade"*)
    ;;
esac
""",
        )

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["HOME"] = str(tmp_path)
        env.pop("SIADA_VERSION", None)
        return env, log_file

    def _run_installer(self, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(REPO_ROOT / "scripts" / "install-siada.sh"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_shell_syntax_valid(self):
        proc = subprocess.run(
            ["/bin/sh", "-n", str(REPO_ROOT / "scripts" / "install-siada.sh")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr

    def test_default_installs_cli_only(self, tmp_path):
        env, log_file = self._make_harness(tmp_path)
        proc = self._run_installer(env)
        assert proc.returncode == 0, proc.stderr
        log = log_file.read_text(encoding="utf-8")
        assert "uv tool install --force --python python3.12 --compile --with pip --default-index https://pypi.org/simple siada-cli@latest" in log
        assert "tool-python" not in log
        assert "siada-browser" not in log

    def test_skips_cli_reinstall_when_already_latest_unless_forced(self, tmp_path):
        env, log_file = self._make_harness(
            tmp_path,
            installed_version="1.7.52",
            pypi_latest="1.7.52",
            create_existing_bins=True,
        )
        proc = self._run_installer(env)
        assert proc.returncode == 0, proc.stderr
        assert "already up to date" in proc.stdout
        assert "uv tool install" not in log_file.read_text(encoding="utf-8")

        # --force overrides skip and forwards --force to python -m siada.desktop_app.
        proc_force = self._run_installer(env, "--force", "--app", "--no-launch")
        assert proc_force.returncode == 0, proc_force.stderr
        log = log_file.read_text(encoding="utf-8")
        assert "uv tool install --force" in log
        assert "tool-python -m siada.desktop_app --force --no-launch" in log

    def test_app_and_browser_and_only_flags(self, tmp_path):
        env, log_file = self._make_harness(
            tmp_path,
            installed_version="1.7.52",
            pypi_latest="1.7.52",
            create_existing_bins=True,
        )
        proc = self._run_installer(env, "--only-app")
        assert proc.returncode == 0, proc.stderr
        log = log_file.read_text(encoding="utf-8")
        assert "uv tool install" not in log
        assert "tool-python -m siada.desktop_app" in log
        assert "siada-browser" not in log

        log_file.write_text("", encoding="utf-8")
        proc2 = self._run_installer(env, "--only-browser")
        assert proc2.returncode == 0, proc2.stderr
        log2 = log_file.read_text(encoding="utf-8")
        assert "uv tool install" not in log2
        assert "siada-browser setup --no-wait --host 127.0.0.1" in log2
        assert "siada-browser start" in log2

    def test_prerelease_version_uses_testpypi_wheel_url(self, tmp_path):
        env, log_file = self._make_harness(tmp_path)
        proc = self._run_installer(env, "--version", "1.7.52rc1", "--app")
        assert proc.returncode == 0, proc.stderr
        log = log_file.read_text(encoding="utf-8")
        assert (
            "--default-index https://pypi.org/simple "
            "https://test-files.pythonhosted.org/siada_cli-1.7.52rc1-py3-none-any.whl"
        ) in log
        assert "tool-python -m siada.desktop_app" in log

    def test_linux_rejects_app_flags_but_allows_cli_and_browser(self, tmp_path):
        env, log_file = self._make_harness(tmp_path, fake_os="Linux")
        for flag in ("--app", "--only-app"):
            proc = self._run_installer(env, flag)
            assert proc.returncode == 1
            assert "macOS and Windows" in proc.stderr
            assert not log_file.exists()

        proc_ok = self._run_installer(env, "--browser")
        assert proc_ok.returncode == 0, proc_ok.stderr
        assert "siada-browser setup --no-wait --host 127.0.0.1" in log_file.read_text(encoding="utf-8")


class TestPackagingAndWebsiteIntegration:
    def test_website_build_publishes_both_browser_and_universal_installers(self, tmp_path):
        from scripts.build_website import build_website

        out = tmp_path / "_site"
        build_website("v1.7.52", out)
        scripts_dir = out / "scripts"
        for name in (
            "install-browser.sh",
            "install-browser.ps1",
            "install-siada.sh",
            "install-siada.ps1",
        ):
            assert (scripts_dir / name).is_file(), f"Missing published script: {name}"

    def test_app_release_workflow_yaml_structure(self):
        workflow_path = REPO_ROOT / ".github" / "workflows" / "app-release.yml"
        data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        assert "build" in data["jobs"]
        assert "manifest" in data["jobs"]
        assert "publish" in data["jobs"]
        platforms = {
            item["platform"]
            for item in data["jobs"]["build"]["strategy"]["matrix"]["include"]
        }
        assert platforms == {"macos-arm64", "macos-x64", "windows-x64"}
