/** Create a fresh, extension-only Chrome Web Store archive. */
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import {
  copyFileSync, cpSync, mkdirSync, mkdtempSync, readFileSync, readdirSync,
  renameSync, rmSync, writeFileSync,
} from "node:fs";
import { basename, dirname, extname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { generateNotices } from "./copy-licenses.mjs";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const extension = join(root, "packages/chrome-extension");
const release = join(root, "release");

if (process.argv.includes("--help")) {
  console.log("Usage: node scripts/pack-extension.mjs\nBuild the extension first with bun run build:extension.");
  process.exit(0);
}
if (process.argv.length > 2) throw new Error("Unknown packaging argument");

function checkBundledScripts(directory) {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) {
      checkBundledScripts(path);
    } else if ([".js", ".mjs", ".map", ".html"].includes(extname(path))) {
      const text = readFileSync(path, "utf8");
      // Check the rejected dependency even when it survives as unused code.
      const patterns = [
        /browser-image-compression/i,
        /\bimportScripts\s*\(\s*['"]https?:\/\//i,
        /\bimport\s*\(\s*['"]https?:\/\//i,
        /<script\b[^>]*\bsrc\s*=\s*['"]https?:\/\//i,
      ];
      if (patterns.some(pattern => pattern.test(text))) {
        throw new Error(`Remote script reference in ${path}`);
      }
    }
  }
}

const manifest = JSON.parse(readFileSync(join(extension, "manifest.json"), "utf8"));
if (manifest.manifest_version !== 3 || !/^\d+(\.\d+){0,3}$/.test(manifest.version)) {
  throw new Error("Expected a Manifest V3 extension with a numeric version");
}
const policy = manifest.content_security_policy?.extension_pages ?? "";
const scriptSources = policy.match(/(?:^|;)\s*script-src\s+([^;]+)/)?.[1].trim().split(/\s+/) ?? [];
if (!scriptSources.includes("'self'")
  || scriptSources.some(source => !["'self'", "'wasm-unsafe-eval'"].includes(source))) {
  throw new Error("The store package must only load scripts bundled with the extension");
}
checkBundledScripts(join(extension, "dist"));

mkdirSync(release, { recursive: true });
const temporary = mkdtempSync(join(release, ".extension-package-"));
try {
  const stage = join(temporary, "extension");
  mkdirSync(stage);
  for (const name of ["manifest.json", "icons", "rules", "dist"]) {
    cpSync(join(extension, name), join(stage, name), { recursive: true });
  }
  copyFileSync(join(root, "LICENSE"), join(stage, "LICENSE"));
  generateNotices({ outputPath: join(stage, "THIRD_PARTY_NOTICES.md") });

  // zip updates existing archives without removing obsolete bundles. Start
  // with an empty archive and replace the release only after it is complete.
  const archive = join(temporary, "extension.zip");
  const zipped = spawnSync("zip", [
    "-qr", archive, "manifest.json", "icons", "rules", "dist",
    "LICENSE", "THIRD_PARTY_NOTICES.md",
  ], { cwd: stage, stdio: "inherit" });
  if (zipped.error) throw zipped.error;
  if (zipped.status !== 0) throw new Error(`zip exited with ${zipped.status}`);

  const filename = `chrome-acp-extension-${manifest.version}.zip`;
  const destination = join(release, filename);
  const digest = createHash("sha256").update(readFileSync(archive)).digest("hex");
  renameSync(archive, destination);
  writeFileSync(destination + ".sha256", `${digest}  ${basename(destination)}\n`);
  console.log(`Created ${destination}`);
  console.log(`SHA256 ${digest}`);
} finally {
  rmSync(temporary, { recursive: true, force: true });
}