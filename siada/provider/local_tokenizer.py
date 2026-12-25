"""Local text tokenization and estimates for projected Chat messages."""

import json
from functools import lru_cache

import tiktoken


@lru_cache(maxsize=128)
def encoding_name(model: str) -> str:
    name = model.removeprefix("openrouter/").removeprefix("openai/").removeprefix("responses/")
    try:
        return tiktoken.encoding_name_for_model(name)
    except KeyError:
        return "cl100k_base"


def count_text(model: str, text: str) -> int:
    return len(tiktoken.get_encoding(encoding_name(model)).encode_ordinary(text))


def count_messages(model: str, messages: list, tools: list | None = None) -> int:
    encoding = tiktoken.get_encoding(encoding_name(model))

    def tokens(value: object) -> int:
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return len(encoding.encode_ordinary(value))

    # Approximate Chat framing: assistant reply primer plus per-message overhead.
    total = 3
    for message in messages:
        total += 3
        for key, value in message.items():
            if value is None:
                continue
            if key == "tool_calls" and isinstance(value, list):
                for call in value:
                    if isinstance(call, dict) and isinstance(call.get("function"), dict):
                        function = call["function"]
                        total += sum(tokens(field) for field in (
                            call.get("id"), function.get("name"), function.get("arguments")
                        ) if field is not None)
                    else:
                        total += tokens(call)
            else:
                total += tokens(value) + (key == "name")
    if tools:
        total += tokens(tools)
    return total