import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";
import notch from "./notch-chat.cjs";

const bundle = process.env.SIADA_TEST_NOTCH_BUNDLE;
const run = promisify(execFile);

test("the focused NotchNotes editor displays and revises partials before finish", {
  skip: !bundle || process.platform !== "darwin",
}, async (t) => {
  const data = await mkdtemp(path.join(tmpdir(), "siada-note-test-"));
  t.after(() => rm(data, { recursive: true, force: true }));
  const bridge = await notch.startNotchNote(() => assert.fail("unexpected save"));
  t.after(() => bridge.close());
  const panel = notch.createNotchPanel(bundle, bridge.socketPath, data);
  t.after(() => panel.stop());
  const cli = async (...args) => {
    const { stdout } = await run(path.join(bundle, "Contents/MacOS/notch-notes"), [...args, "--json"], {
      env: { ...process.env, NOTCHNOTES_SOCKET_PATH: path.join(path.dirname(bridge.socketPath), "panel.sock"),
        NOTCHNOTES_DATA_DIR: data, NOTCHNOTES_NO_AUTO_LAUNCH: "1" },
    });
    return JSON.parse(stdout);
  };
  await panel.open();
  let session;
  for (let i = 0; !session && i < 40; i++) {
    await delay(50);
    session = await panel.startDictation();
  }
  assert.ok(session, "the note editor has keyboard focus");
  const before = (await cli("get")).text;
  const waitForText = async (fragment) => {
    for (let i = 0; i < 40; i++) {
      const { text } = await cli("get");
      if (text.includes(fragment)) return text;
      await delay(50);
    }
    assert.fail("partial did not reach the active note during recording");
  };
  session.replaceText("你好🌱");
  await waitForText("你好🌱");
  session.replaceText("您好🌿");
  assert.ok(!(await waitForText("您好🌿")).includes("你好🌱"));
  assert.equal(await session.close(true), true);
  assert.equal((await cli("get")).text, before);

  session = await panel.startDictation();
  assert.ok(session);
  session.replaceText("最终结果");
  assert.equal(await session.close(false), true);
  await waitForText("最终结果");
  await cli("panel", "close");
  assert.equal(await panel.startDictation(), null);
  await panel.open({ edge: "right", displayID: 0, x: 0, y: 0, flash: false });
  assert.equal((await cli("panel", "close")).isExpanded, false);
});