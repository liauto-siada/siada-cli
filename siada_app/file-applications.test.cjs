const assert = require("node:assert/strict");
const { mkdtemp, rm, writeFile } = require("node:fs/promises");
const { tmpdir } = require("node:os");
const path = require("node:path");
const { test } = require("node:test");
const { listFileApplications } = require("./file-applications.cjs");

test("macOS returns distinct menu icons for applications that open HTML", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const directory = await mkdtemp(path.join(tmpdir(), "siada-file-applications-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const file = path.join(directory, "Menu icon test.html");
  await writeFile(file, "<!doctype html><title>Menu icon test</title>");

  const apps = await listFileApplications(file);
  assert.ok(apps.some((application) => application.primary), "expected a default HTML application");
  const icons = apps.flatMap((application) => application.icon ? [application.icon] : []);
  assert.ok(icons.length >= 2, "expected icons for at least two HTML applications");
  assert.ok(new Set(icons.map(({ data }) => data)).size >= 2, "expected distinct application icons");
  for (const { data, scaleFactor } of icons) {
    const png = Buffer.from(data, "base64");
    assert.equal(png.subarray(0, 8).toString("hex"), "89504e470d0a1a0a");
    assert.equal(png.readUInt32BE(16), 16 * scaleFactor);
    assert.equal(png.readUInt32BE(20), 16 * scaleFactor);
  }
});