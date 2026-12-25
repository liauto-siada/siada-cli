const fs = require("node:fs");
const { homedir } = require("node:os");
const path = require("node:path");

function isMac(platform = process.platform) {
  return platform === "darwin";
}

function isWindows(platform = process.platform) {
  return platform === "win32";
}

function pathFor(platform) {
  return isWindows(platform) ? path.win32 : path.posix;
}

function resolveCliCommand({
  acpCommand,
  platform = process.platform,
  env = process.env,
  homeDir = homedir(),
  existsSync = fs.existsSync,
} = {}) {
  if (acpCommand) return acpCommand;
  const p = pathFor(platform);
  if (isWindows(platform)) {
    const base = env.USERPROFILE || homeDir;
    const candidates = [
      p.join(base, ".local", "share", "siada_cli_venv_3.12", "Scripts", "siada-cli.exe"),
      p.join(base, ".local", "bin", "siada-cli.exe"),
      p.join(base, ".local", "bin", "siada-cli.cmd"),
    ];
    for (const candidate of candidates) {
      if (existsSync(candidate)) return candidate;
    }
    return "siada-cli.exe";
  }
  return p.join(homeDir, ".local/bin/siada-cli");
}

function quoteCmdArg(value) {
  const text = String(value);
  if (/[\r\n\0%]/.test(text)) {
    throw new Error("Command argument contains invalid characters for cmd.exe");
  }
  return `"${text.replace(/"/g, '""')}"`;
}

function buildCliExecSpec(command, args = [], { platform = process.platform, env = process.env } = {}) {
  if (!isWindows(platform)) {
    return { file: command, args: [...args], options: {} };
  }
  if (/\.(cmd|bat)$/i.test(command)) {
    const commandLine = [command, ...args].map(quoteCmdArg).join(" ");
    return {
      file: env.ComSpec || "cmd.exe",
      args: ["/d", "/v:off", "/s", "/c", `"${commandLine}"`],
      options: { windowsHide: true, windowsVerbatimArguments: true },
    };
  }
  return {
    file: command,
    args: [...args],
    options: { windowsHide: true },
  };
}

function resolveHelpersDir(resourcesPath, platform = process.platform) {
  const p = pathFor(platform);
  return isWindows(platform) ? p.join(resourcesPath, "helpers") : p.join(resourcesPath, "../Helpers");
}

function resolveAgentDesktopCommand(resourcesPath, platform = process.platform) {
  const p = pathFor(platform);
  return p.join(resolveHelpersDir(resourcesPath, platform), isWindows(platform) ? "agent-desktop.exe" : "agent-desktop");
}

function resolveDictationHelperPath(resourcesPath, platform = process.platform) {
  const p = pathFor(platform);
  return p.join(resolveHelpersDir(resourcesPath, platform), isWindows(platform) ? "siada-dictation-helper.exe" : "siada-dictation-helper");
}

function mainWindowChromeOptions(platform = process.platform) {
  if (isWindows(platform)) {
    return {
      backgroundColor: "#f7f9f8",
      autoHideMenuBar: true,
    };
  }
  return {
    titleBarStyle: "hiddenInset",
    transparent: true,
    backgroundColor: "#00000000",
    // Keep the native buttons aligned with the workspace header controls.
    trafficLightPosition: { x: 14, y: 18 },
    vibrancy: "sidebar",
    visualEffectState: "active",
  };
}

function reloadShortcutLabel(platform = process.platform) {
  return isWindows(platform) ? "Ctrl+R" : "⌘R";
}

function defaultDictationShortcut(platform = process.platform) {
  return isWindows(platform) ? "Alt+Shift+Space" : "Fn";
}

function supportsGhosttyTaskDispatch(platform = process.platform) {
  return isMac(platform);
}

function buildFixtureHomeEnv(baseEnv, homePath, platform = process.platform) {
  return isWindows(platform)
    ? { ...baseEnv, HOME: homePath, USERPROFILE: homePath }
    : { ...baseEnv, HOME: homePath };
}

module.exports = {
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
};
