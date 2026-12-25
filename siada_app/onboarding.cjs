const { readFile, writeFile, rename } = require("node:fs/promises");
const path = require("node:path");

module.exports = function onboarding(directory, preview) {
  const file = path.join(directory, "onboarding.json");
  let accounts = {};
  let queue = Promise.resolve();
  async function update(key, change) {
    if (!preview) {
      try {
        accounts = JSON.parse(await readFile(file, "utf8")).accounts;
        if (!accounts || typeof accounts !== "object" || Array.isArray(accounts)) throw Error("Invalid accounts");
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
        accounts = {};
      }
    }
    const current = accounts[key] || { status: "new", lastStep: 0 };
    if (!change) return { ...current, key };
    const { status, lastStep } = change;
    if (change.key !== key || !["completed", "skipped", "in_progress"].includes(status)
      || !Number.isInteger(lastStep) || lastStep < 0 || lastStep > 5) throw Error("Invalid tour update");
    const now = new Date().toISOString();
    accounts[key] = { version: 1, status, lastStep, firstShownAt: current.firstShownAt || now,
      completedAt: status === "completed" ? now : null };
    if (!preview) {
      await writeFile(`${file}.tmp`, JSON.stringify({ accounts }), { mode: 0o600 });
      await rename(`${file}.tmp`, file);
    }
  }
  return (key, change) => {
    const task = queue.then(() => update(key, change));
    queue = task.catch(() => {});
    return task;
  };
};