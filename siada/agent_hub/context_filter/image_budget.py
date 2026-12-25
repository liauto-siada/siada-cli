"""Local token budget projection for typed images on Chat-compatible routes."""

from __future__ import annotations

import base64
from io import BytesIO
from math import ceil
from typing import Any

IMAGE_PART_TYPES = ("input_image", "image_url", "image")
_BASE_IMAGE_TOKENS = 85
_UNKNOWN_IMAGE_TOKENS = _BASE_IMAGE_TOKENS + 8 * 170
_IMAGE_HEADER_CHARS = 64 * 1024


def inline_image_payload(part: dict) -> tuple[str | None, Any]:
    """Describe inline data and requested detail without resolving references."""
    location = part.get("image_url")
    detail = part.get("detail", "auto")
    if isinstance(location, dict):
        detail = location.get("detail", detail)
        location = location.get("url")
    if isinstance(location, str):
        if location.startswith("data:image/") and ";base64," in location[:128]:
            return location, detail
        return None, detail
    source = part.get("source")
    if part.get("type") == "image" and isinstance(source, dict):
        if source.get("type") == "base64" and isinstance(source.get("data"), str):
            return source["data"], detail
    if part.get("type") == "image" and isinstance(part.get("data"), str):
        return part["data"], detail
    return None, detail


def _estimate_image(part: dict) -> tuple[int, str]:
    inline, detail = inline_image_payload(part)
    # Preserve the ordinary LiteLLM low/inline-auto estimate. This is a budget
    # heuristic, not the provider's model-specific billing or token count.
    if detail == "low":
        return _BASE_IMAGE_TOKENS, "low"
    if inline and detail == "auto":
        return _BASE_IMAGE_TOKENS, "auto_floor"
    if inline and detail == "high":
        from PIL import Image

        try:
            start = inline.index(",", 0, 128) + 1 if inline.startswith("data:") else 0
            # Read only enough for the header; never decompress pixels or fetch URLs.
            prefix = base64.b64decode(inline[start:start + _IMAGE_HEADER_CHARS], validate=True)
            with Image.open(BytesIO(prefix), formats=("PNG", "JPEG", "GIF", "WEBP", "BMP")) as image:
                width, height = image.size
            if width > 0 and height > 0:
                scale = min(1, 768 / min(width, height), 2000 / max(width, height))
                tiles = ceil(width * scale / 512) * ceil(height * scale / 512)
                return _BASE_IMAGE_TOKENS + 170 * tiles, "high_tiles"
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            pass
    # No dimensions are available for a remote URL/file ID. Do not fetch it
    # during admission and do not pretend its short reference is the image cost.
    return _UNKNOWN_IMAGE_TOKENS, "unknown_reserve"


def project_images_for_counting(items: list) -> tuple[list, int, set[str]]:
    """Remove image payloads from the text projection, leaving the wire input untouched."""
    image_tokens = 0
    estimators: set[str] = set()

    def project(parts: list) -> list:
        nonlocal image_tokens
        kept = []
        for part in parts:
            if not isinstance(part, dict):
                kept.append(part)
            elif part.get("type") in IMAGE_PART_TYPES:
                tokens, estimator = _estimate_image(part)
                image_tokens += tokens
                estimators.add(estimator)
            elif part.get("type") == "tool_result" and isinstance(part.get("content"), list):
                kept.append({**part, "content": project(part["content"])})
            else:
                kept.append(part)
        return kept

    projected = []
    for item in items:
        if not isinstance(item, dict):
            projected.append(item)
            continue
        key = "output" if item.get("type") in ("function_call_output", "custom_tool_call_output") else "content"
        parts = item.get(key)
        if isinstance(parts, list):
            before = image_tokens
            kept = project(parts)
            if image_tokens != before:
                item = {**item, key: kept}
        projected.append(item)
    return (projected if image_tokens else items), image_tokens, estimators