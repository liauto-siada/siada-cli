from __future__ import annotations

import json
from typing import Any

from siada.provider import local_tokenizer

from siada.provider.gemini.converter import function_declarations, project_history_instruction
from siada.provider.gemini.replay import decode_replay


_MEDIA_TOKENS = 8192


def estimate_input_tokens(
    items: Any, tools=None, *, model_name: str = "gemini", diagnostics: dict[str, Any] | None = None,
) -> int:
    texts: list[str] = []
    media_blocks = 0
    source = f"google-genai:tiktoken:{local_tokenizer.encoding_name(model_name)}"

    def measure(value: Any) -> int:
        nonlocal media_blocks
        if isinstance(value, dict):
            if value.get("type") in {"input_image", "image_url"}:
                media_blocks += 1
                return _MEDIA_TOKENS
            total = 4
            for key, entry in value.items():
                if key in {"inline_data", "file_data"}:
                    media_blocks += 1
                    total += _MEDIA_TOKENS
                elif key not in {"thought_signature", "thoughtSignature", "provider_data"}:
                    total += measure(entry)
            return total
        if isinstance(value, list):
            return sum(measure(entry) for entry in value)
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if text:
            texts.append(text)
        return 0

    if isinstance(items, str):
        count = measure(items)
    else:
        count = 0
        for item in items:
            metadata = decode_replay(item)
            if metadata is not None:
                if "contents" in metadata:
                    count += measure(metadata["contents"])
                elif "parts" in metadata:
                    count += measure([record["part"] for record in metadata["parts"]])
            else:
                count += measure(project_history_instruction(item) if isinstance(item, dict) else item)
    if tools:
        count += measure([declaration.model_dump(mode="json", exclude_none=True) for declaration in function_declarations(tools, [])])
    if texts:
        combined = "\n".join(texts) if len(texts) > 1 else texts[0]
        try:
            count += local_tokenizer.count_text(model_name, combined)
        except Exception:
            count += max(1, len(combined) // 4)
            source = "google-genai:char_fallback:text/4"
    if diagnostics is not None:
        diagnostics["tokenizer_source"] = source
        if media_blocks:
            # Native file/inline data can also be non-image media.
            diagnostics.update(native_media_tokens=media_blocks * _MEDIA_TOKENS, image_estimator="gemini:media_reserve")
    return count
