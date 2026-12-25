const assert = require("node:assert/strict");
const test = require("node:test");
const { randomUUID } = require("node:crypto");
const { setTimeout: delay } = require("node:timers/promises");

const origin = process.env.SIADA_DESKTOP_ACP_TEST_ORIGIN;
const cwd = process.env.SIADA_DESKTOP_ACP_TEST_WORKSPACE;

test("shared conversation uses the page host for attachments, permissions, steering, replay and cancellation", {
  skip: !origin, timeout: 30_000,
}, async (t) => {
  const { createAcpSessionClient } = await import("../../siada_ui/public/conversation.js");
  const { validateConversationFiles } = await import("../../siada_ui/public/conversation-attachments.js");
  let cookie = "";
  const mcpServers = [{ name: "siada-desktop", command: "/fixture/agent-desktop", args: ["mcp"], env: [] }];
  const clientId = randomUUID();
  const storage = new Map();
  async function connect({ id = clientId, values = storage, promptTimeouts } = {}) {
    const acp = createAcpSessionClient({
      workspace: cwd, clientName: "siada-desktop", clientId: id, mcpServers, promptTimeouts,
      getOrigin: () => origin,
      storage: { getItem: (key) => values.get(key), setItem: (key, value) => values.set(key, value) },
      async fetchImpl(route, options) {
        const headers = new Headers(options.headers);
        headers.set("Origin", origin);
        if (cookie) headers.set("Cookie", cookie);
        const response = await fetch(`${origin}${route}`, { ...options, headers });
        cookie = response.headers.get("set-cookie")?.split(";")[0] ?? cookie;
        return response;
      },
      openSocket: (url) => new WebSocket(url.href, { headers: { Origin: origin, Cookie: cookie } }),
    });
    t.after(() => acp.close());
    await acp.connect();
    assert.equal(acp.status, "connected", acp.error);
    return acp;
  }
  const active = (acp) => acp.sessions.get(acp.activeId);
  async function waitFor(check, description) {
    const deadline = Date.now() + 5000;
    while (!check()) {
      assert(Date.now() < deadline, `Timed out waiting for ${description}`);
      await delay(10, undefined, { signal: t.signal });
    }
  }
  let acp = await connect();
  const initial = active(acp);
  assert.equal(initial.cwd, cwd);
  assert.equal(initial.configOptions.find(({ id }) => id === "model").currentValue, "fixture-standard");
  await acp.config("model", "fixture-fast");
  const attachment = new File([new Uint8Array(12 * 1024 * 1024)], "large fixture.pdf");
  validateConversationFiles([attachment]);
  assert.throws(() => validateConversationFiles([attachment, new File(["a"], "small.txt")]), /12 MiB/);
  const uri = `attachment:///${encodeURIComponent(attachment.name)}`;
  const blocks = [
    { type: "text", text: "Fixture large attachment" },
    { type: "resource", resource: { uri, mimeType: "application/pdf", blob: Buffer.from(await attachment.arrayBuffer()).toString("base64") } },
  ];
  assert.equal((await acp.sendPrompt(blocks)).stopReason, "end_turn");

  const turnId = randomUUID();
  const inFlight = acp.sendPrompt([{ type: "text", text: "Fixture consent" }], { id: turnId });
  const lostConnection = assert.rejects(inFlight, /连接已关闭/);
  await waitFor(() => acp.permissions.has("fixture-consent"), "the permission prompt");
  assert.equal(acp.permissions.get("fixture-consent").promptId, turnId);
  acp.close();
  await lostConnection;

  acp = await connect();
  const restored = active(acp);
  assert.equal(restored.id, initial.id);
  assert.equal(restored.configOptions.find(({ id }) => id === "model").currentValue, "fixture-fast");
  assert.equal(restored.pendingPrompt, turnId);
  assert.equal(acp.permissions.get("fixture-consent").promptId, turnId);
  assert.equal(restored.plan[0].content, "Read fixture");
  assert.deepEqual(restored.messages.find((row) => row.text === "Fixture large attachment").attachments,
    [{ type: "resource", uri, mimeType: "application/pdf" }]);
  await acp.steer("Continue after authorization");
  assert.equal(acp.respond("fixture-consent", "unknown-option"), undefined);
  assert.equal(acp.respond("fixture-consent", "once"), true);
  await waitFor(() => !restored.busy, "the restored turn to complete");
  assert.equal(restored.stopReason, "end_turn");

  const cancelId = randomUUID();
  const cancelled = acp.sendPrompt([{ type: "text", text: "Fixture wait" }], { id: cancelId });
  await waitFor(() => restored.activeTools.size, "the running tool");
  assert.equal(acp.cancel(), true);
  assert.equal((await cancelled).stopReason, "cancelled");
  assert(!restored.messages.some((message) => message.text?.includes("LATE CHUNK")));

  const expiring = await connect({ id: randomUUID(), values: new Map(), promptTimeouts: { idle: 150, tool: 1000, cancel: 150 } });
  await assert.rejects(expiring.sendPrompt([{ type: "text", text: "Fixture silence" }]),
    /Siada ACP 等待超时/);
});