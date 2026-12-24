"""Exercise the bundled image compressor with native Chromium canvas APIs."""

import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--browser", type=Path)
    args = parser.parse_args()
    module = args.module.read_text(encoding="utf-8")
    origin = "http://image-compression.test"
    requests = []
    errors = []

    with sync_playwright() as playwright:
        launch_options = {"headless": True}
        if args.browser:
            launch_options["executable_path"] = str(args.browser)
        browser = playwright.chromium.launch(**launch_options)
        try:
            page = browser.new_page()
            page.on("request", lambda request: requests.append(request.url))
            page.on("pageerror", lambda error: errors.append(str(error)))

            def serve(route):
                if route.request.url == f"{origin}/image-compression.js":
                    route.fulfill(content_type="text/javascript", body=module)
                elif route.request.url == f"{origin}/":
                    route.fulfill(
                        content_type="text/html",
                        headers={
                            "Content-Security-Policy": (
                                "default-src 'none'; script-src 'self'; "
                                "img-src blob: data:; object-src 'none'"
                            )
                        },
                        body="<!doctype html><title>Image compression regression</title>",
                    )
                else:
                    route.abort()

            page.route("**/*", serve)
            page.goto(origin + "/")
            page.wait_for_load_state("networkidle")
            results = page.evaluate(
                """async () => {
                  const { compressImage } = await import("/image-compression.js");
                  const results = [];
                  const limits = { maxSizeMB: 2, maxWidthOrHeight: 2048 };
                  const blobFromCanvas = canvas => new Promise(
                    resolve => canvas.toBlob(resolve, "image/png")
                  );
                  async function noise(width, height) {
                    const canvas = document.createElement("canvas");
                    canvas.width = width;
                    canvas.height = height;
                    const context = canvas.getContext("2d");
                    const pixels = context.createImageData(width, height);
                    let seed = 123456789;
                    for (let i = 0; i < pixels.data.length; i += 4) {
                      seed ^= seed << 13;
                      seed ^= seed >>> 17;
                      seed ^= seed << 5;
                      pixels.data[i] = seed & 255;
                      pixels.data[i + 1] = (seed >>> 8) & 255;
                      pixels.data[i + 2] = (seed >>> 16) & 255;
                      pixels.data[i + 3] = 255;
                    }
                    context.putImageData(pixels, 0, 0);
                    const blob = await blobFromCanvas(canvas);
                    canvas.width = 0;
                    canvas.height = 0;
                    return blob;
                  }
                  async function check(name, file, options = limits) {
                    const output = await compressImage(file, options);
                    const bitmap = await createImageBitmap(output);
                    const maxBytes = Math.floor(options.maxSizeMB * 1024 * 1024);
                    if (output.type !== "image/jpeg" || output.size > maxBytes
                        || Math.max(bitmap.width, bitmap.height) > options.maxWidthOrHeight) {
                      throw new Error(name + ": MIME, size or dimension limit violated");
                    }
                    const result = {
                      name, inputBytes: file.size, outputBytes: output.size,
                      width: bitmap.width, height: bitmap.height
                    };
                    bitmap.close();
                    results.push(result);
                    return result;
                  }
                  const landscape = await noise(3072, 2304);
                  if (landscape.size <= 2 * 1024 * 1024) {
                    throw new Error("Landscape fixture must trigger attachment compression");
                  }
                  const wide = await check("large landscape PNG", landscape);
                  if (wide.width !== 2048 || wide.height !== 1536) {
                    throw new Error("Landscape aspect ratio changed");
                  }
                  const portrait = await noise(2304, 3072);
                  const tall = await check("large portrait PNG", portrait);
                  if (tall.width !== 1536 || tall.height !== 2048) {
                    throw new Error("Portrait aspect ratio changed");
                  }
                  const resized = await check("dimension retry for a tight size limit",
                    landscape, { maxSizeMB: 0.05, maxWidthOrHeight: 2048 });
                  if (resized.width >= 2048
                      || Math.abs(resized.width / resized.height - 4 / 3) > 0.01) {
                    throw new Error("Tight size limit did not resize proportionally");
                  }

                  const canvas = document.createElement("canvas");
                  canvas.width = 200;
                  canvas.height = 100;
                  canvas.getContext("2d").fillRect(50, 25, 100, 50);
                  const transparent = await compressImage(await blobFromCanvas(canvas), limits);
                  const decoded = await createImageBitmap(transparent);
                  const context = canvas.getContext("2d");
                  context.drawImage(decoded, 0, 0);
                  const corner = [...context.getImageData(0, 0, 1, 1).data];
                  decoded.close();
                  if (corner.slice(0, 3).some(value => value < 250) || corner[3] !== 255) {
                    throw new Error("Transparent pixels did not become white in JPEG");
                  }
                  results.push({ name: "transparent PNG uses a white JPEG background", corner });
                  canvas.width = 0;
                  canvas.height = 0;

                  const svg = new Blob([
                    '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40">'
                    + '<rect width="80" height="40" fill="red"/></svg>'
                  ], { type: "image/svg+xml" });
                  const svgResult = await check("HTML image decoder fallback for SVG", svg);
                  if (svgResult.width !== 80 || svgResult.height !== 40) {
                    throw new Error("A small SVG was enlarged");
                  }

                  for (const options of [
                    { maxSizeMB: 0, maxWidthOrHeight: 2048 },
                    { maxSizeMB: 2, maxWidthOrHeight: Infinity },
                    { maxSizeMB: 2, maxWidthOrHeight: 0.5 },
                  ]) {
                    let rejected = false;
                    try { await compressImage(landscape, options); }
                    catch { rejected = true; }
                    if (!rejected) throw new Error("Invalid limits were accepted");
                  }
                  results.push({ name: "invalid compression limits are rejected" });
                  let invalidRejected = false;
                  try {
                    await compressImage(new Blob(["invalid"], { type: "image/png" }), limits);
                  } catch { invalidRejected = true; }
                  if (!invalidRejected) throw new Error("An invalid image was accepted");
                  results.push({ name: "invalid image data is rejected" });

                  const originalDecoder = window.createImageBitmap;
                  const originalEncoder = HTMLCanvasElement.prototype.toBlob;
                  const resources = [];
                  window.createImageBitmap = async (...args) => {
                    const bitmap = await originalDecoder(...args);
                    const close = bitmap.close.bind(bitmap);
                    bitmap.close = () => {
                      resources.push("bitmap closed");
                      close();
                    };
                    return bitmap;
                  };
                  HTMLCanvasElement.prototype.toBlob = function(callback) {
                    resources.push(this);
                    queueMicrotask(() => callback(null));
                  };
                  let encodeRejected = false;
                  try { await compressImage(landscape, limits); }
                  catch { encodeRejected = true; }
                  finally {
                    window.createImageBitmap = originalDecoder;
                    HTMLCanvasElement.prototype.toBlob = originalEncoder;
                  }
                  if (!encodeRejected || !resources.includes("bitmap closed")
                      || !resources.some(value => typeof value === "object"
                        && value.width === 0 && value.height === 0)) {
                    throw new Error("Failed encoding leaked image/canvas resources");
                  }
                  results.push({ name: "encoding failure releases native image resources" });
                  return results;
                }"""
            )
            assert not errors, errors
            assert all(url.startswith(origin + "/") for url in requests), requests
            assert set(requests) == {
                origin + "/",
                origin + "/image-compression.js",
            }, requests
            print(json.dumps(
                {"browser": browser.version, "checks": results, "requests": requests},
                ensure_ascii=False,
                indent=2,
            ))
        finally:
            browser.close()


if __name__ == "__main__":
    main()