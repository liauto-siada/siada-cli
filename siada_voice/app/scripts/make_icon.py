#!/usr/bin/env python3
"""Package the flagship Skydive-Agent artwork into macOS AppIcon.icns, BrandMark.png, and README assets/logo.png."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter


def apply_macos_squircle(src: Image.Image, size: int = 1024) -> Image.Image:
    """Place artwork inside a macOS icon squircle with subtle glass rim & drop shadow."""
    S = size * 2
    pad = int(S * 0.088)
    inner = S - 2 * pad
    radius = int(inner * 0.225)

    art = src.convert("RGBA").resize((inner, inner), Image.Resampling.LANCZOS)
    mask = Image.new("L", (inner, inner), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, inner - 1, inner - 1], radius=radius, fill=255)

    squircle = Image.new("RGBA", (inner, inner), (0, 0, 0, 0))
    squircle.paste(art, (0, 0), mask)

    rim = Image.new("RGBA", (inner, inner), (0, 0, 0, 0))
    ImageDraw.Draw(rim).rounded_rectangle(
        [2, 2, inner - 3, inner - 3],
        radius=radius - 2,
        outline=(165, 243, 252, 95),
        width=5,
    )
    squircle = Image.alpha_composite(squircle, rim)

    canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    shadow_mask = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow_mask).rounded_rectangle(
        [pad, pad + int(S * 0.016), S - pad, S - pad + int(S * 0.016)],
        radius=radius,
        fill=(2, 8, 28, 120),
    )
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(radius=int(S * 0.022)))
    canvas = Image.alpha_composite(canvas, shadow_mask)
    canvas.paste(squircle, (pad, pad), mask)
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def make_tight_squircle(src: Image.Image, size: int = 256) -> Image.Image:
    S = size * 4
    art = src.convert("RGBA").resize((S, S), Image.Resampling.LANCZOS)
    radius = int(S * 0.225)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=radius, fill=255)
    mark = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    mark.paste(art, (0, 0), mask)
    rim = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(rim).rounded_rectangle(
        [4, 4, S - 5, S - 5],
        radius=radius - 4,
        outline=(165, 243, 252, 95),
        width=6,
    )
    mark = Image.alpha_composite(mark, rim)
    return mark.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    app_dir = Path(__file__).resolve().parent.parent
    repo_root = app_dir.parent
    res_dir = app_dir / "Resources"
    assets_dir = repo_root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    src_path = Path(sys.argv[1]) if len(sys.argv) > 1 else (assets_dir / "logo-source.jpg")
    if not src_path.exists():
        raise FileNotFoundError(f"Missing master artwork at {src_path}")

    with Image.open(src_path) as raw:
        icon_1024 = apply_macos_squircle(raw, size=1024)
        brand_mark = make_tight_squircle(raw, size=256)

    brand_mark.save(res_dir / "BrandMark.png", format="PNG", optimize=True)
    brand_mark.save(assets_dir / "logo.png", format="PNG", optimize=True)

    iconset = res_dir / "AppIcon.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True, exist_ok=True)

    for base_sz in (16, 32, 128, 256, 512):
        icon_1024.resize((base_sz, base_sz), Image.Resampling.LANCZOS).save(iconset / f"icon_{base_sz}x{base_sz}.png")
        icon_1024.resize((base_sz * 2, base_sz * 2), Image.Resampling.LANCZOS).save(
            iconset / f"icon_{base_sz}x{base_sz}@2x.png"
        )

    icns_out = res_dir / "AppIcon.icns"
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(icns_out)], check=True)
    shutil.rmtree(iconset)
    print(f"Generated {icns_out} ({icns_out.stat().st_size} bytes), BrandMark.png, and assets/logo.png")


if __name__ == "__main__":
    main()
