const { createServer } = require("node:http");
const { execFile, spawn } = require("node:child_process");
const { once } = require("node:events");
const { connect } = require("node:net");
const { randomUUID } = require("node:crypto");
const { mkdtemp, rm } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { promisify } = require("node:util");

const run = promisify(execFile);
const maxNoteLength = 10_000;
const maxRequestBytes = maxNoteLength * 4;

function socketReady(socketPath) {
  return new Promise((resolve) => {
    const socket = connect(socketPath);
    const finish = (ready) => {
      socket.destroy();
      resolve(ready);
    };
    socket.once("connect", () => finish(true));
    socket.once("error", () => finish(false));
    socket.setTimeout(250, () => finish(false));
  });
}

function createNotchPanel(bundle, saveSocket, dataDirectory) {
  const ipcSocket = path.join(path.dirname(saveSocket), "panel.sock");
  const command = path.join(bundle, "Contents", "MacOS", "notch-notes");
  const env = {
    ...process.env,
    NOTCHNOTES_SOCKET_PATH: ipcSocket,
    NOTCHNOTES_NO_AUTO_LAUNCH: "1",
  };
  let starting;
  let helper;
  let generation = 0;

  function panelRequest(payload, timeout = 1000) {
    return new Promise((resolve) => {
      const socket = connect(ipcSocket);
      let reply = "";
      socket.setEncoding("utf8");
      socket.setTimeout(timeout, () => socket.destroy());
      socket.once("connect", () => socket.write(`${JSON.stringify(payload)}\n`));
      socket.on("data", (chunk) => { reply += chunk; });
      socket.once("error", () => resolve(null));
      socket.once("close", () => {
        try { resolve(JSON.parse(reply)); } catch { resolve(null); }
      });
    });
  }

  async function dictationRequest(id, phase, text) {
    const reply = await panelRequest({
      action: "siadaDictation", dictationSession: id, dictationPhase: phase, text,
    });
    return reply?.ok === true;
  }

  function prepare() {
    starting ??= (async () => {
      const requested = generation;
      if (await socketReady(ipcSocket)) return;
      if (generation !== requested) return;
      const child = spawn(path.join(bundle, "Contents", "MacOS", "NotchNotes"), [], {
        env: {
          ...env,
          SIADA_NOTCH_OWNER_PID: String(process.pid),
          SIADA_NOTCH_SAVE_SOCKET: saveSocket,
          ...(dataDirectory ? { NOTCHNOTES_DATA_DIR: dataDirectory } : {}),
        },
        stdio: "ignore",
      });
      helper = child;
      const clear = () => { if (helper === child) helper = undefined; };
      child.once("error", clear);
      child.once("exit", clear);
      for (let attempt = 0; attempt < 50; attempt++) {
        if (helper !== child || child.killed) break;
        if (await socketReady(ipcSocket)) return;
        await delay(100);
      }
      throw new Error("The embedded quick note panel did not start");
    })().finally(() => { starting = undefined; });
    return starting;
  }

  return {
    prepare,
    stop() {
      generation++;
      helper?.kill();
    },
    async startDictation() {
      const id = randomUUID();
      if (!await dictationRequest(id, "begin")) return null;
      let pending = Promise.resolve(true);
      return {
        status: "ready",
        replaceText(text) {
          pending = pending.then((ok) => ok && dictationRequest(id, "update", text));
        },
        async close(cancel) {
          const ok = await pending;
          return await dictationRequest(id, cancel ? "cancel" : "finish") && ok;
        },
      };
    },
    async open(origin) {
      await prepare();
      if (origin) {
        const reply = await panelRequest({ action: "panel", panelCommand: "open", dockNote: origin }, 5000);
        if (!reply?.ok || !reply.panel?.isExpanded) throw new Error("The docked quick note panel did not open");
        return;
      }
      const { stdout } = await run(command, ["panel", "open", "--json"], { env, timeout: 5000 });
      if (!JSON.parse(stdout).isExpanded) throw new Error("The quick note panel did not open");
    },
  };
}

async function startNotchNote(saveNote, toggleDictation, openSiada) {
  const privateDirectory = await mkdtemp(path.join(tmpdir(), "siada-notch-"));
  const socketPath = path.join(privateDirectory, "note.sock");
  const server = createServer({ requestTimeout: 5000 }, async (request, response) => {
    const command = request.url === "/dictation" ? toggleDictation
      : request.url === "/open-app" ? openSiada : undefined;
    if (request.method === "POST" && command &&
        !request.headers["transfer-encoding"] && Number(request.headers["content-length"] ?? 0) === 0) {
      try {
        if (command()) response.writeHead(200).end("accepted");
        else response.writeHead(409).end();
      } catch {
        response.writeHead(503).end();
      }
      return;
    }
    const id = request.headers["x-siada-request-id"];
    if (request.method !== "POST" || request.url !== "/note" ||
        request.headers["content-type"] !== "text/plain; charset=utf-8" ||
        typeof id !== "string" || !/^[\da-f-]{36}$/i.test(id)) {
      response.writeHead(400).end();
      return;
    }
    let size = 0;
    const chunks = [];
    try {
      for await (const chunk of request) {
        size += chunk.length;
        if (size > maxRequestBytes) {
          response.writeHead(413).end();
          return;
        }
        chunks.push(chunk);
      }
      const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(Buffer.concat(chunks));
      if (!text.trim() || [...text].length > maxNoteLength) {
        response.writeHead(400).end();
        return;
      }
      await saveNote(id, text);
      response.writeHead(201).end("saved");
    } catch {
      response.writeHead(503).end();
    }
  });
  try {
    server.listen(socketPath);
    await once(server, "listening");
  } catch (error) {
    server.close();
    await rm(privateDirectory, { recursive: true, force: true });
    throw error;
  }
  return {
    socketPath,
    async close() {
      server.close();
      server.closeAllConnections();
      await rm(privateDirectory, { recursive: true, force: true });
    },
  };
}

module.exports = { createNotchPanel, startNotchNote };