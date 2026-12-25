const { randomUUID } = require("node:crypto");
const { mkdir, rm } = require("node:fs/promises");
const { createServer } = require("node:net");

const MAX_MESSAGE_BYTES = 256 * 1024;

// Launch Services only receives a rendezvous ID. The settings payload, including
// newly entered credentials, travels over a private, short-lived Unix socket.
async function requestVoiceSettings(sendCommand, request) {
  const id = randomUUID();
  const directory = `/tmp/siada-voice-${id}`;
  const payload = JSON.stringify(request) + "\n";
  if (Buffer.byteLength(payload) > MAX_MESSAGE_BYTES) throw new Error("语音助手设置过长。");
  await mkdir(directory, { mode: 0o700 });
  const server = createServer();
  let connection;
  let timeout;
  try {
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(`${directory}/settings.sock`, resolve);
    });
    return await new Promise((resolve, reject) => {
      timeout = setTimeout(() => reject(new Error("语音助手设置未响应，请检查语音组件版本后重试。")), 35_000);
      server.once("connection", (socket) => {
        connection = socket;
        server.close();
        const chunks = [];
        let bytes = 0;
        socket.on("error", reject);
        socket.on("close", () => reject(new Error("语音助手已断开，请重试。")));
        socket.on("data", (chunk) => {
          bytes += chunk.length;
          if (bytes > MAX_MESSAGE_BYTES) {
            reject(new Error("语音助手返回的设置过长。"));
            return;
          }
          chunks.push(chunk);
        });
        socket.once("end", () => {
          try { resolve(JSON.parse(Buffer.concat(chunks).toString("utf8"))); }
          catch { reject(new Error("无法读取语音助手返回的设置。")); }
        });
        socket.write(payload);
      });
      sendCommand("settings-request", id).catch(reject);
    });
  } finally {
    clearTimeout(timeout);
    connection?.destroy();
    if (server.listening) server.close();
    await rm(directory, { recursive: true, force: true });
  }
}

module.exports = { requestVoiceSettings };