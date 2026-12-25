const { execFile } = require("node:child_process");
const { homedir } = require("node:os");
const path = require("node:path");
const { promisify } = require("node:util");
const { lstat, open, realpath } = require("node:fs/promises");
const { constants } = require("node:fs");
const { fileURLToPath, pathToFileURL } = require("node:url");
const { buildCliExecSpec, resolveCliCommand } = require("./platform.cjs");

const run = promisify(execFile);

function createJournal({ command, fixtureOrigin }) {
  let discovering;
  let connection;

  async function serviceInstance(origin, timeout) {
    const response = await fetch(`${origin}/api/status`, {
      signal: AbortSignal.timeout(timeout), redirect: "error",
    });
    if (!response.ok) return;
    const status = await response.json();
    if (status.business_ready === true && status.url === origin) return status.instance_id;
  }

  function connect() {
    discovering ??= (async () => {
      if (connection &&
          await serviceInstance(connection.origin, 750).catch(() => undefined) === connection.instance) {
        return connection;
      }
      connection = undefined;
      let origin = fixtureOrigin;
      if (!origin) {
        const cliCommand = resolveCliCommand({ acpCommand: command });
        const spec = buildCliExecSpec(cliCommand, ["--web-url"]);
        origin = (await run(spec.file, spec.args, {
          ...spec.options, timeout: 35_000, maxBuffer: 64 * 1024,
        })).stdout.trim();
      }
      if (!/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(origin)) {
        throw new Error("Unexpected Siada page service address");
      }
      const instance = await serviceInstance(origin, 3000);
      if (!instance) throw new Error("The local Siada page service is unavailable");
      connection = { origin, instance };
      return connection;
    })().finally(() => { discovering = undefined; });
    return discovering;
  }

  return {
    async serviceOrigin() { return (await connect()).origin; },
    async saveQuickNote(requestId, content) {
      const { origin } = await connect();
      const response = await fetch(`${origin}/api/entries/quick`, {
        method: "POST",
        headers: { Origin: origin, "Content-Type": "application/json" },
        body: JSON.stringify({ requestId, content }),
        redirect: "error",
        signal: AbortSignal.timeout(5000),
      });
      if (response.status !== 201 || !Number.isSafeInteger((await response.json()).id)) {
        throw new Error(`Unexpected journal save response (${response.status})`);
      }
    },
  };
}

async function readMarkdownImages(documentPath, refs) {
  const result = { images: [], refs: [] };
  if (!path.isAbsolute(documentPath) || !/\.md$/i.test(documentPath) || !Array.isArray(refs) || refs.length > 1000) return result;
  const files = new Map();
  for (const ref of refs) {
    if (typeof ref !== "string" || !ref || /[\x00-\x1f\\]/.test(ref) || ref.startsWith("//")) continue;
    let filename;
    try {
      const base = ref.startsWith("~/") ? pathToFileURL(path.join(homedir(), "/")) : pathToFileURL(documentPath);
      const url = new URL(ref.startsWith("~/") ? ref.slice(2) : ref, base);
      if (url.protocol !== "file:" || url.host) continue;
      filename = fileURLToPath(url);
      if (!/\.(png|jpe?g|webp)$/i.test(filename)) continue;
      filename = await realpath(filename);
    } catch { continue; }
    if (!/\.(png|jpe?g|webp)$/i.test(filename) || /[\x00-\x1f]/.test(filename)) continue;
    if (!files.has(filename)) files.set(filename, []);
    files.get(filename).push(ref);
  }
  if (!files.size) return result;
  const openFlags = constants.O_RDONLY
    | (typeof constants.O_NOFOLLOW === "number" ? constants.O_NOFOLLOW : 0)
    | (typeof constants.O_NONBLOCK === "number" ? constants.O_NONBLOCK : 0);
  let total = 0;
  for (const [filename, references] of files) {
    let handle;
    try {
      const linkStat = await lstat(filename);
      if (linkStat.isSymbolicLink() || !linkStat.isFile()) continue;
      handle = await open(filename, openFlags);
      const stat = await handle.stat();
      if (!stat.isFile() || !stat.size) continue;
      if (result.images.length >= 32 || stat.size > 16 * 1024 ** 2 || total + stat.size > 64 * 1024 ** 2) {
        throw new Error("随手记最多 32 张图片，单张最多 16 MiB，合计最多 64 MiB。");
      }
      const data = Buffer.alloc(stat.size);
      let offset = 0;
      while (offset < data.length) {
        const { bytesRead } = await handle.read(data, offset, data.length - offset, offset);
        if (!bytesRead) break;
        offset += bytesRead;
      }
      if (offset !== stat.size) continue;
      const mime = data.subarray(0, 8).equals(Buffer.from("89504e470d0a1a0a", "hex")) ? "image/png"
        : data.subarray(0, 3).equals(Buffer.from("ffd8ff", "hex")) ? "image/jpeg"
        : data.toString("ascii", 0, 4) === "RIFF" && data.toString("ascii", 8, 12) === "WEBP" ? "image/webp" : null;
      if (!mime) continue;
      total += data.length;
      const index = result.images.push(`data:${mime};base64,${data.toString("base64")}`) - 1;
      for (const ref of references) result.refs.push([ref, index]);
    } catch (error) {
      if (!["ENOENT", "EPERM", "EACCES", "ELOOP"].includes(error.code)) throw error;
    } finally { await handle?.close(); }
  }
  return result;
}

module.exports = { createJournal, readMarkdownImages };