const { execFile } = require("node:child_process");
const { promisify } = require("node:util");

const run = promisify(execFile);
const fileApplicationsScript = `
ObjC.import("AppKit");

function readIcon(workspace, path) {
  const size = 16;
  const icon = workspace.iconForFile(path);
  const image = $.NSImage.alloc.initWithSize($.NSMakeSize(size, size));
  image.lockFocus;
  try {
    icon.drawInRect($.NSMakeRect(0, 0, size, size));
  } finally {
    image.unlockFocus;
  }
  const bitmap = $.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
  const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
  const data = ObjC.unwrap(png.base64EncodedStringWithOptions(0));
  return data ? { data, scaleFactor: bitmap.pixelsWide / size } : null;
}

function run(argv) {
  const workspace = $.NSWorkspace.sharedWorkspace;
  const file = $.NSURL.fileURLWithPath(argv[0]);
  const apps = workspace.URLsForApplicationsToOpenURL(file);
  const primary = ObjC.unwrap(workspace.URLForApplicationToOpenURL(file).path);
  const rows = [];
  for (let index = 0; index < apps.count; index++) {
    const path = ObjC.unwrap(apps.objectAtIndex(index).path);
    const name = ObjC.unwrap($.NSFileManager.defaultManager.displayNameAtPath(path));
    let icon = null;
    try {
      icon = readIcon(workspace, path);
    } catch {
      // Keep the application in the menu when its icon cannot be read.
    }
    rows.push({ path, name, primary: path === primary, icon });
  }
  return JSON.stringify(rows);
}`;

async function listFileApplications(file) {
  if (process.platform !== "darwin") return [];
  return run("/usr/bin/osascript", ["-l", "JavaScript", "-e", fileApplicationsScript, file],
    { timeout: 3000, maxBuffer: 4 * 1024 * 1024 })
    .then(({ stdout }) => JSON.parse(stdout), () => []);
}

module.exports = { listFileApplications };