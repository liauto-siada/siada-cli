"""Regressions for image accounting independent of text and schema counting."""

import copy

import httpx
import pytest

from siada.agent_hub.context_filter.utils import calculate_tokens, estimate_tokens
from siada.provider.token_counting import TokenCountingInfo
from tests.fixtures.compaction_images import png_data_url, synthetic_images


def image(url: str, detail: str = "auto") -> dict:
    return {"type": "input_image", "image_url": url, "detail": detail}


def request(*parts: dict) -> list:
    return [{"role": "user", "content": [{"type": "input_text", "text": "Inspect evidence."}, *parts]}]


@pytest.mark.parametrize("with_file", [False, True])
@pytest.mark.parametrize("detail", ["auto", "high"])
def test_inline_images_are_charged_by_detail_not_base64_length(synthetic_images, with_file, detail):
    flat, detailed, large = [png_data_url(synthetic_images[key]) for key in ("flat", "detailed", "large")]
    assert len(detailed) > 100 * len(flat)
    attachments = [{"type": "input_file", "file_url": "https://synthetic.invalid/report.pdf"}] if with_file else []
    info = TokenCountingInfo("gpt-5.4", "responses")
    small_request = request(image(flat, detail), *attachments)
    before = copy.deepcopy(small_request)
    first, second, bigger = {}, {}, {}
    baseline = calculate_tokens(info.model_name, request(*attachments), counting_info=info)
    small = calculate_tokens(info.model_name, small_request, counting_info=info, diagnostics=first)
    detailed_count = calculate_tokens(info.model_name, request(image(detailed, detail), *attachments), counting_info=info, diagnostics=second)
    calculate_tokens(info.model_name, request(image(large, detail), *attachments), counting_info=info, diagnostics=bigger)

    assert small == detailed_count > baseline
    assert first == second
    assert first["image_tokens"] == (85 if detail == "auto" else 255)
    assert bigger["image_tokens"] == (85 if detail == "auto" else 765)
    assert first["image_estimator"] == ("local:auto_floor" if detail == "auto" else "local:high_tiles")
    assert first["tokenizer_source"].startswith("char_fallback:json/4" if with_file else "tiktoken:")
    assert estimate_tokens(small_request) == estimate_tokens(request(image(detailed, detail), *attachments))
    assert small_request == before


def test_referenced_images_get_a_budget_without_fetching_urls(monkeypatch):
    def fail_if_fetched(*args, **kwargs):
        pytest.fail("Budget estimation must not fetch images")

    monkeypatch.setattr(httpx.Client, "get", fail_if_fetched)
    info = TokenCountingInfo("gpt-5.4", "responses")
    attachments = [
        {"type": "input_image", "file_id": "file-synthetic-reference", "detail": "auto"},
        image("https://synthetic.invalid/design.png", "high"),
    ]
    details = {}
    count = calculate_tokens(info.model_name, request(*attachments), counting_info=info, diagnostics=details)
    assert details["image_tokens"] == 2 * 1445
    assert details["image_estimator"] == "local:unknown_reserve"
    assert details["tokenizer_source"].startswith("tiktoken:")
    assert count > 2_890


def test_only_typed_images_are_projected_from_tool_and_anthropic_content(synthetic_images):
    raw = png_data_url(synthetic_images["flat"]).split(",", 1)[1]
    picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": raw}}
    text = {"type": "text", "text": 'Quote: {"type":"image","data":"text"}'}
    items = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_mock", "content": [picture, text]}]}]
    details = {}
    count = calculate_tokens("claude-sonnet-4-5", items, diagnostics=details)
    assert details["image_tokens"] == 85
    assert 85 < count < len(raw) // 4
    assert items[0]["content"][0]["content"] == [picture, text]