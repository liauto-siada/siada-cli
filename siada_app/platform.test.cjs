const test = require("node:test");
const assert = require("node:assert/strict");
const {
  isMac,
  isWindows,
  resolveCliCommand,
  buildCliExecSpec,
  resolveHelpersDir,
  resolveAgentDesktopCommand,
  resolveDictationHelperPath,
  mainWindowChromeOptions,
  reloadShortcutLabel,
  defaultDictationShortcut,
  supportsGhosttyTaskDispatch,
  buildFixtureHomeEnv,
} = require("./platform.cjs");

test("platform predicates distinguish darwin and win32", () => {
  assert.equal(isMac("darwin"), true);
  assert.equal(isMac("win32"), false);
  assert.equal(isWindows("win32"), true);
  assert.equal(isWindows("darwin"), false);
});

test("resolveCliCommand preserves explicit acpCommand and macOS default", () => {
  assert.equal(
    resolveCliCommand({ acpCommand: "/custom/siada-cli", platform: "darwin", homeDir: "/Users/alice" }),
    "/custom/siada-cli",
  );
  assert.equal(
    resolveCliCommand({ acpCommand: "C:\\venv\\Scripts\\siada-cli.exe", platform: "win32", homeDir: "C:\\Users\\alice" }),
    "C:\\venv\\Scripts\\siada-cli.exe",
  );
  assert.equal(
    resolveCliCommand({ platform: "darwin", homeDir: "/Users/alice" }),
    "/Users/alice/.local/bin/siada-cli",
  );
});

test("resolveCliCommand follows Windows candidate priority", () => {
  const env = { USERPROFILE: "C:\\Users\\alice" };
  const venvExe = "C:\\Users\\alice\\.local\\share\\siada_cli_venv_3.12\\Scripts\\siada-cli.exe";
  const binExe = "C:\\Users\\alice\\.local\\bin\\siada-cli.exe";
  const binCmd = "C:\\Users\\alice\\.local\\bin\\siada-cli.cmd";

  assert.equal(
    resolveCliCommand({ platform: "win32", env, existsSync: (p) => p === venvExe || p === binCmd }),
    venvExe,
  );
  assert.equal(
    resolveCliCommand({ platform: "win32", env, existsSync: (p) => p === binExe || p === binCmd }),
    binExe,
  );
  assert.equal(
    resolveCliCommand({ platform: "win32", env, existsSync: (p) => p === binCmd }),
    binCmd,
  );
  assert.equal(
    resolveCliCommand({ platform: "win32", env, existsSync: () => false }),
    "siada-cli.exe",
  );
});

test("buildCliExecSpec handles darwin, win32 .exe, and win32 .cmd", () => {
  assert.deepEqual(
    buildCliExecSpec("/Users/alice/.local/bin/siada-cli", ["--web-url"], { platform: "darwin" }),
    { file: "/Users/alice/.local/bin/siada-cli", args: ["--web-url"], options: {} },
  );
  assert.deepEqual(
    buildCliExecSpec("C:\\venv\\Scripts\\siada-cli.exe", ["--web-url"], { platform: "win32" }),
    { file: "C:\\venv\\Scripts\\siada-cli.exe", args: ["--web-url"], options: { windowsHide: true } },
  );
  assert.deepEqual(
    buildCliExecSpec("C:\\Users\\R&D Alice\\.local\\bin\\siada-cli.cmd", ["--desktop-account", "status"], {
      platform: "win32",
      env: { ComSpec: "C:\\Windows\\System32\\cmd.exe" },
    }),
    {
      file: "C:\\Windows\\System32\\cmd.exe",
      args: ["/d", "/v:off", "/s", "/c", '""C:\\Users\\R&D Alice\\.local\\bin\\siada-cli.cmd" "--desktop-account" "status""'],
      options: { windowsHide: true, windowsVerbatimArguments: true },
    },
  );
  assert.throws(() => buildCliExecSpec("C:\\a.cmd", ["foo\nbar"], { platform: "win32" }));
  assert.throws(() => buildCliExecSpec("C:\\a.cmd", ["%PATH%"], { platform: "win32" }));
});

test("helper and executable paths match macOS and Windows layouts", () => {
  assert.equal(resolveHelpersDir("/Applications/Siada.app/Contents/Resources", "darwin"), "/Applications/Siada.app/Contents/Helpers");
  assert.equal(
    resolveAgentDesktopCommand("/Applications/Siada.app/Contents/Resources", "darwin"),
    "/Applications/Siada.app/Contents/Helpers/agent-desktop",
  );
  assert.equal(
    resolveDictationHelperPath("/Applications/Siada.app/Contents/Resources", "darwin"),
    "/Applications/Siada.app/Contents/Helpers/siada-dictation-helper",
  );

  assert.equal(resolveHelpersDir("C:\\Users\\alice\\AppData\\Local\\Programs\\Siada\\resources", "win32"), "C:\\Users\\alice\\AppData\\Local\\Programs\\Siada\\resources\\helpers");
  assert.equal(
    resolveAgentDesktopCommand("C:\\Siada\\resources", "win32"),
    "C:\\Siada\\resources\\helpers\\agent-desktop.exe",
  );
  assert.equal(
    resolveDictationHelperPath("C:\\Siada\\resources", "win32"),
    "C:\\Siada\\resources\\helpers\\siada-dictation-helper.exe",
  );
});

test("window chrome, shortcut labels, Ghostty flag, and fixture home env match platform", () => {
  const macChrome = mainWindowChromeOptions("darwin");
  assert.equal(macChrome.titleBarStyle, "hiddenInset");
  assert.equal(macChrome.transparent, true);
  assert.equal(macChrome.vibrancy, "sidebar");

  const winChrome = mainWindowChromeOptions("win32");
  assert.equal(winChrome.titleBarStyle, undefined);
  assert.equal(winChrome.titleBarOverlay, undefined);
  assert.equal(winChrome.autoHideMenuBar, true);
  assert.equal(winChrome.backgroundColor, "#f7f9f8");
  assert.equal(winChrome.transparent, undefined);

  assert.equal(reloadShortcutLabel("darwin"), "⌘R");
  assert.equal(reloadShortcutLabel("win32"), "Ctrl+R");
  assert.equal(defaultDictationShortcut("darwin"), "Fn");
  assert.equal(defaultDictationShortcut("win32"), "Alt+Shift+Space");
  assert.equal(supportsGhosttyTaskDispatch("darwin"), true);
  assert.equal(supportsGhosttyTaskDispatch("win32"), false);

  const macEnv = buildFixtureHomeEnv({ FOO: "1" }, "/tmp/home", "darwin");
  assert.deepEqual(macEnv, { FOO: "1", HOME: "/tmp/home" });

  const winEnv = buildFixtureHomeEnv({ FOO: "1" }, "C:\\temp\\home", "win32");
  assert.deepEqual(winEnv, { FOO: "1", HOME: "C:\\temp\\home", USERPROFILE: "C:\\temp\\home" });
});
