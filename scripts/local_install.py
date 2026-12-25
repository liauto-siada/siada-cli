"""Build from a checkout and switch the user's installation after validation."""

import contextlib
import fcntl
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
BIN = HOME / ".local/bin"
STORE = HOME / ".local/share/siada-source"
APP = HOME / "Applications/Siada.app"
COMMANDS = ("siada-cli", "siada-acp", "siada-browser")
ARCH = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64"}.get(platform.machine())
NODE = "24.21.0"
NODE_HASHES = {
    "darwin-arm64": "bed7eea5325e1108f32ce5228ddd6a5f0f08a499ee42aa7442aea583702f6057",
    "darwin-x64": "1462cb3b3046b815cf8ea436d3da450ec1a9f11dac7e5a46b0ada5305d7e8097",
    "linux-arm64": "724282c3b43aec998aa9527380465b45d229e021b58035f5f4f63095eabfe5d5",
    "linux-x64": "6e1db87ef58b8819e5d5402eff1536491b18edd8eb7bee5ef7897876e88dc5ff",
}
ELECTRON = "44.9.3"
ELECTRON_HASHES = {
    "arm64": "4af51382278d00291dfcda265eddd9bab6e98cebb09f46aadc8438bf606de162",
    "x64": "451363b59bb7d2c1c9e0c4baa99106004eaabe724aa21a0c6b4c87469293531a",
}


def run(*args: str | Path, cwd: Path = HOME) -> None:
    subprocess.run(args, cwd=cwd, check=True)


def output(*args: str | Path, timeout: int = 45) -> str:
    return subprocess.check_output(args, cwd=HOME, text=True, timeout=timeout).strip()


def download(url: str, digest: str) -> Path:
    cache = STORE / "downloads"
    cache.mkdir(exist_ok=True)
    target = cache / url.rsplit("/", 1)[1]

    def valid(path: Path) -> bool:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest

    if target.is_file() and valid(target):
        return target
    print(f"Downloading {target.name}", flush=True)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        partial = Path(folder) / target.name
        run("curl", "-fL", "--proto", "=https", "--retry", "2", "--connect-timeout", "20",
            "--max-time", "900", "-o", partial, url)
        if not valid(partial):
            raise RuntimeError(f"Checksum mismatch for {target.name}")
        partial.replace(target)
    return target


def prepare_node() -> Path:
    node = shutil.which("node")
    if node and shutil.which("npm") and output(node, "-p", "process.versions.node.split('.')[0]") == "24":
        return Path(node)
    tag = f"{sys.platform}-{ARCH}"
    if tag not in NODE_HASHES:
        raise RuntimeError("Install Node.js 24 and npm for this platform.")
    name = f"node-v{NODE}-{tag}"
    runtime = STORE / name
    if not runtime.exists():
        archive = download(f"https://nodejs.org/dist/v{NODE}/{name}.tar.gz", NODE_HASHES[tag])
        with tempfile.TemporaryDirectory(dir=STORE) as folder:
            run("tar", "-xzf", archive, "-C", folder)
            (Path(folder) / name).rename(runtime)
    os.environ["PATH"] = f"{runtime}/bin:{os.environ['PATH']}"
    return runtime / "bin/node"


def build_cli(folder: Path, node: Path) -> Path:
    print("Building terminal UI and CLI", flush=True)
    # Keep generated bundles and npm ci's dependency cleanup out of the checkout.
    source = folder / "source"
    ignored = shutil.ignore_patterns("node_modules", "__pycache__", ".venv", "*.pyc", ".env", ".env.*")
    for name in ("siada", "siada_ui", "siada_cli_ui"):
        shutil.copytree(ROOT / name, source / name, ignore=ignored)
    for name in ("pyproject.toml", "agent_config.yaml", "README.md", "LICENSE", "NOTICE", "docs/CREDITS.md",
                 "chrome-acp/LICENSE", "chrome-acp/THIRD_PARTY_NOTICES.md"):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, source / name)
    ui = source / "siada_cli_ui"
    run("npm", "ci", "--no-audit", "--no-fund", cwd=ui)
    run("npm", "run", "build:all", cwd=ui)
    run("uv", "build", "--wheel", "--out-dir", folder, cwd=source)
    wheel, = folder.glob("*.whl")
    # Console scripts embed the absolute interpreter path. Never move the venv.
    env = folder / "venv"
    run("uv", "venv", "--python", sys.executable, env)
    run("uv", "pip", "install", "--python", env / "bin/python", wheel)
    run(env / "bin/python", "-I", "-c",
        "import siada.entrypoint.siadahub, siada.config.conf_store, siada.services.auto_update")
    (env / "node/bin").mkdir(parents=True)
    (env / "node/bin/node").symlink_to(node)
    for command in COMMANDS:
        if not os.access(env / "bin" / command, os.X_OK):
            raise RuntimeError(f"Missing installed command {command}")
    version = tomllib.loads((source / "pyproject.toml").read_text())["tool"]["poetry"]["version"]
    if output(env / "bin/siada-cli", "--version") != f"siada-cli {version}":
        raise RuntimeError("Installed CLI version differs from the checkout.")
    shutil.rmtree(source)
    wheel.unlink()
    return env


def build_app(folder: Path) -> Path:
    runtime = os.environ.get("SIADA_APP_RUNTIME")
    if not runtime:
        if ARCH not in ELECTRON_HASHES:
            raise RuntimeError("Unsupported macOS processor.")
        filename = f"electron-v{ELECTRON}-darwin-{ARCH}.zip"
        archive = download(f"https://github.com/electron/electron/releases/download/v{ELECTRON}/{filename}",
                           ELECTRON_HASHES[ARCH])
        run("ditto", "-x", "-k", archive, folder / "electron")
        runtime = folder / "electron/Electron.app"
    print("Building Siada.app", flush=True)
    run("bash", ROOT / "siada_app/build-macos.sh", runtime, os.getenv("SIADA_APP_ASAR", ""),
        "Siada", "ai.siada.desktop", folder, cwd=ROOT)
    app = folder / "Siada.app"
    if os.getenv("SIADA_SKIP_VOICE_APP") != "true" and not (app / "Contents/Helpers/Siada Voice.app").is_dir():
        raise RuntimeError("Missing bundled Siada Voice.app")
    if not os.environ.get("SIADA_APP_RUNTIME"):
        run("codesign", "--verify", "--deep", "--strict", app)
    return app


def quit_installed_app() -> None:
    """Ask only the bundle at the installation path to quit normally."""
    if APP.exists():
        run("osascript", "-l", "JavaScript", "-e", """
        ObjC.import('AppKit');
        function run(argv) {
          const apps = $.NSWorkspace.sharedWorkspace.runningApplications;
          for (let i = 0; i < apps.count; i++) {
            const app = apps.objectAtIndex(i);
            if (ObjC.unwrap(app.bundleURL.path) !== argv[0]) continue;
            app.terminate;
            // NSRunningApplication updates its state on the main run loop.
            const deadline = $.NSDate.dateWithTimeIntervalSinceNow(10);
            while (!app.terminated && deadline.timeIntervalSinceNow > 0) {
              $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.1));
            }
            if (!app.terminated) throw Error("Quit Siada and retry the installation.");
          }
        }""", APP)


@contextlib.contextmanager
def replace_installation(replacements: dict[Path, Path], backup: Path):
    """Restore existing entry points, including dangling links, on failure."""
    backup.mkdir(mode=0o700)
    saved = []
    try:
        for target, staged in replacements.items():
            old = backup / target.name
            if os.path.lexists(target):
                target.rename(old)
            saved.append((target, staged, old))
            staged.rename(target)
        yield
    except BaseException:
        for target, staged, old in reversed(saved):
            if os.path.lexists(target):
                target.rename(staged)
            if os.path.lexists(old):
                old.rename(target)
        raise


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    app_requested = mode != "--only-cli"
    cli_requested = mode != "--only-app"
    STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
    BIN.mkdir(parents=True, exist_ok=True)
    with (STORE / "install.lock").open("a") as lock, contextlib.ExitStack() as stack:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not cli_requested and not os.access(BIN / "siada-cli", os.X_OK):
            raise RuntimeError("Install the CLI first or run without --only-app.")
        node = prepare_node()
        release = Path(tempfile.mkdtemp(prefix="release-", dir=STORE))
        cleanup = stack.enter_context(contextlib.ExitStack())
        cleanup.callback(shutil.rmtree, release, ignore_errors=True)
        replacements = {}
        if cli_requested:
            env = build_cli(release, node)
            for command in COMMANDS:
                staged = release / command
                staged.symlink_to(env / "bin" / command)
                replacements[BIN / command] = staged
        if app_requested:
            APP.parent.mkdir(parents=True, exist_ok=True)
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=APP.parent)))
            replacements[APP] = build_app(stage)
            quit_installed_app()
        backup = release / "previous"
        cleanup.pop_all()
        with replace_installation(replacements, backup):
            cli = BIN / "siada-cli"
            print(output(cli, "--version"), flush=True)
            if app_requested and cli_requested:
                run(env / "bin/python", "-I", ROOT / "scripts/start_desktop.py", cli, APP, backup)
            elif app_requested:
                run("open", "-n", "--env", f"SIADA_APP_ACP_COMMAND={cli}", APP)
        print(f"Installed from {ROOT}\nPrevious files, if any, are in {backup}")
        if str(BIN) not in os.environ.get("ORIGINAL_PATH", "").split(os.pathsep):
            print('To run siada-cli from your shell, add ~/.local/bin to PATH.')


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Installation failed. {error}") from error