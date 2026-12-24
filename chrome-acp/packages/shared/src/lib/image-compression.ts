export interface ImageCompressionOptions {
  maxSizeMB: number;
  maxWidthOrHeight: number;
}

interface DecodedImage {
  source: CanvasImageSource;
  width: number;
  height: number;
  release: () => void;
}

async function decodeImage(file: Blob): Promise<DecodedImage> {
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
      return {
        source: bitmap,
        width: bitmap.width,
        height: bitmap.height,
        release: () => bitmap.close(),
      };
    } catch {
      // SVG and some browser decoders need an HTML image instead.
    }
  }

  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    return {
      source: image,
      width: image.naturalWidth,
      height: image.naturalHeight,
      release: () => URL.revokeObjectURL(url),
    };
  } catch (error) {
    URL.revokeObjectURL(url);
    throw new Error("Unable to decode the attached image", { cause: error });
  }
}

function encodeJpeg(canvas: HTMLCanvasElement, quality: number): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (!blob || blob.type !== "image/jpeg") {
        reject(new Error("Unable to encode the attached image as JPEG"));
      } else {
        resolve(blob);
      }
    }, "image/jpeg", quality);
  });
}

/**
 * Compress attachments using native browser APIs. All executable logic is
 * bundled with the client; decoding and JPEG encoding need no worker scripts.
 */
export async function compressImage(
  file: Blob,
  options: ImageCompressionOptions,
): Promise<Blob> {
  const { maxSizeMB, maxWidthOrHeight } = options;
  if (!Number.isFinite(maxSizeMB) || maxSizeMB <= 0
    || !Number.isFinite(maxWidthOrHeight) || maxWidthOrHeight < 1) {
    throw new Error("Image compression limits must be positive finite numbers");
  }
  const maxBytes = Math.floor(maxSizeMB * 1024 * 1024);
  if (maxBytes < 1) {
    throw new Error("Image compression size limit must be at least one byte");
  }

  const image = await decodeImage(file);
  const canvas = document.createElement("canvas");
  try {
    if (image.width < 1 || image.height < 1) {
      throw new Error("The attached image has invalid dimensions");
    }
    const scale = Math.min(1, Math.floor(maxWidthOrHeight) / Math.max(image.width, image.height));
    let width = Math.max(1, Math.floor(image.width * scale));
    let height = Math.max(1, Math.floor(image.height * scale));
    const context = canvas.getContext("2d");
    if (!context) {
      throw new Error("Image compression requires a 2D canvas");
    }

    for (let resizeAttempt = 0; resizeAttempt < 10; resizeAttempt++) {
      canvas.width = width;
      canvas.height = height;
      // Match the existing JPEG conversion behavior for transparent images.
      context.fillStyle = "white";
      context.fillRect(0, 0, width, height);
      context.drawImage(image.source, 0, 0, width, height);

      const fullQuality = await encodeJpeg(canvas, 1);
      if (fullQuality.size <= maxBytes) {
        return fullQuality;
      }

      let lowerQuality = 0.5;
      let upperQuality = 1;
      let best = await encodeJpeg(canvas, lowerQuality);
      if (best.size <= maxBytes) {
        // Keep the largest dimensions and find a quality that fits the limit.
        for (let qualityAttempt = 0; qualityAttempt < 5; qualityAttempt++) {
          const quality = (lowerQuality + upperQuality) / 2;
          const candidate = await encodeJpeg(canvas, quality);
          if (candidate.size <= maxBytes) {
            best = candidate;
            lowerQuality = quality;
          } else {
            upperQuality = quality;
          }
        }
        return best;
      }

      if (width === 1 && height === 1) {
        break;
      }
      // Draw from the decoded original on every retry to avoid accumulating
      // artifacts. Shrink only when a moderate JPEG quality still cannot fit.
      const resizeScale = Math.min(0.8, Math.sqrt(maxBytes / best.size) * 0.9);
      width = Math.max(1, Math.floor(width * resizeScale));
      height = Math.max(1, Math.floor(height * resizeScale));
    }

    throw new Error("Unable to compress the attached image within the size limit");
  } finally {
    image.release();
    canvas.width = 0;
    canvas.height = 0;
  }
}