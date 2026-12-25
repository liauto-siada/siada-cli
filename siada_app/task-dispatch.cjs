const { execFile } = require("node:child_process");
const { promisify, stripVTControlCharacters } = require("node:util");
const fs = require("node:fs/promises");
const { constants } = require("node:fs");
const { randomUUID, createHash } = require("node:crypto");
const { homedir } = require("node:os");
const path = require("node:path");

const exec = promisify(execFile);
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const python = "/usr/bin/python3";
const ghostty = "/Applications/Ghostty.app";
const script = path.join(__dirname.replace(/app\.asar$/, "app.asar.unpacked"), "siada-task.py");
const shellArg = (value) => `'${value.replaceAll("'", "'\\''")}'`;
const launchHerdr = 'for name in $(/usr/bin/env | /usr/bin/sed -n "s/^\\(HERDR_[A-Za-z0-9_]*\\)=.*/\\1/p"); do unset "$name"; done; exec "$@"';

async function findExecutable(name) {
  for (const directory of [path.join(homedir(), ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]) {
    const candidate = path.join(directory, name);
    if (await fs.access(candidate, constants.X_OK).then(() => true, () => false)) return candidate;
  }
  throw new Error(`找不到 ${name}`);
}

async function installHook() {
  const content = await fs.readFile(script);
  const version = createHash("sha256").update(content).digest("hex").slice(0, 12);
  const name = `siada-task-result-${version}`;
  const plugins = path.join(homedir(), ".siada-cli/plugins");
  await fs.mkdir(plugins, { recursive: true });
  const target = path.join(plugins, name);
  if (await fs.access(path.join(target, ".claude-plugin/plugin.json")).then(() => true, () => false)) return;
  const staging = await fs.mkdtemp(path.join(plugins, ".siada-task-"));
  try {
    await fs.mkdir(path.join(staging, ".claude-plugin"));
    await fs.writeFile(path.join(staging, "hook.py"), content, { mode: 0o600 });
    const command = `if [ -n "\${SIADA_TASK_RESULT_DIR:-}" ]; then ${python} "$CLAUDE_PLUGIN_ROOT/hook.py"; fi`;
    await fs.writeFile(path.join(staging, "hooks.json"), JSON.stringify({
      SessionStart: [{ command }], UserPromptSubmit: [{ command }], PostTurn: [{ command }],
    }));
    await fs.writeFile(path.join(staging, ".claude-plugin/plugin.json"), JSON.stringify({
      name, version: "1.0.0", description: "Siada chat task result", hooks: "hooks.json",
    }));
    await fs.rename(staging, target).catch(async (error) => {
      if (!["EEXIST", "ENOTEMPTY"].includes(error.code)) throw error;
      await fs.access(path.join(target, ".claude-plugin/plugin.json"));
    });
  } finally {
    await fs.rm(staging, { recursive: true, force: true });
  }
}

async function readJSON(file) {
  try {
    return JSON.parse(await fs.readFile(file, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    return null;
  }
}

function createDispatcher(directory, notify, { fixture = false, liveTest = false } = {}) {
  const jobs = new Map();
  const snapshot = () => [...jobs.values()].reverse();
  let testPort;

  function update(job, changes) {
    Object.assign(job, changes);
    notify(snapshot());
  }

  async function execute(job) {
    const [herdr, siada] = await Promise.all([findExecutable("herdr"), fixture ? "--fixture" : findExecutable("siada-cli")]);
    await fs.access(path.join(ghostty, "Contents/MacOS/ghostty"), constants.X_OK);
    if (!fixture) await installHook();
    await fs.mkdir(directory, { recursive: true, mode: 0o700 });
    const taskDirectory = path.join(await fs.realpath(directory), job.id);
    const workspace = path.join(taskDirectory, "workspace");
    await fs.mkdir(workspace, { recursive: true, mode: 0o700 });
    await fs.writeFile(path.join(taskDirectory, "prompt.txt"), job.task, { mode: 0o600, flag: "wx" });
    const session = `siada-${job.id}`;
    const env = { ...process.env };
    for (const key of Object.keys(env)) if (key.startsWith("HERDR_")) delete env[key];
    const call = async (...args) => {
      const { stdout } = await exec(herdr, ["--session", session, ...args], {
        env, timeout: 4_000, maxBuffer: 512_000,
      });
      return stdout;
    };
    const launchArgs = ["/bin/sh", "-c", launchHerdr, "siada-herdr", herdr, "--session", session];
    await exec("/usr/bin/open", [
      "-na", ghostty, "--args", "--config-default-files=false", "--window-save-state=never", "--initial-window=true",
      "-e", ...launchArgs,
    ], { env, timeout: 8_000 });
    // Ghostty can take several seconds to attach. Poll the same session throughout startup.
    const deadline = Date.now() + 25_000;
    while (!(await call("workspace", "list").then(() => true, () => false))) {
      if (Date.now() >= deadline) throw new Error("Ghostty 中的 Herdr 会话在 25 秒内未就绪");
      await delay(350);
    }
    const response = JSON.parse(await call("workspace", "create", "--cwd", workspace, "--label", "Siada Task", "--focus"));
    const root = response.result?.root_pane;
    const pane = typeof root === "string" ? root : root?.id ?? root?.pane_id;
    if (!pane) throw new Error("Herdr 没有返回任务 pane");
    if (liveTest && !testPort) throw new Error("Missing local test endpoint");
    const args = [python, script, "run", taskDirectory, siada];
    if (liveTest) args.push(String(testPort));
    const command = args.map(shellArg).join(" ");
    try {
      await call("pane", "run", pane, command);
      update(job, { status: "running", output: "" });
      let failures = 0;
      while (true) {
        const result = await readJSON(path.join(taskDirectory, "result.json"));
        if (result?.version === 2 && result.taskId === job.id && typeof result.text === "string" && result.text) {
          return result.text;
        }
        const exited = await readJSON(path.join(taskDirectory, "exit.json"));
        if (exited) throw new Error(`Siada CLI 已退出（${exited.code}），未收到任务结果`);
        try {
          const raw = await call("pane", "read", pane, "--source", "visible", "--format", "text", "--raw");
          const output = stripVTControlCharacters(raw).replace(/\r/g, "").trimEnd().slice(-20_000);
          if (output !== job.output) update(job, { output });
          failures = 0;
        } catch {
          if (++failures >= 5) throw new Error("Herdr 任务 pane 已断开");
        }
        await delay(850);
      }
    } finally {
      if (fixture || liveTest) {
        await call("session", "stop", session).catch(() => {});
        await call("session", "delete", session).catch(() => {});
      }
    }
  }

  function start(task, finish) {
    const job = { id: randomUUID(), task, status: "starting", output: "" };
    jobs.set(job.id, job);
    notify(snapshot(), true);
    void execute(job).then((text) => {
      update(job, { status: "done" });
      finish(`**Siada 任务结果**\n\n${text}`);
    }, (error) => {
      const text = error.code ? `任务启动或读取失败（${error.code}）` : error.message;
      update(job, { status: "error", result: text });
      finish(`**Siada 任务失败**\n\n${text}`);
    });
  }

  return {
    start, snapshot,
    setTestPort(port) {
      if (!liveTest || !Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid local test port");
      testPort = port;
    },
  };
}

module.exports = { createDispatcher };