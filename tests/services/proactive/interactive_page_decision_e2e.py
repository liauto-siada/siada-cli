"""Opt-in semantic regression cases through the real page decision model."""

import pytest

from siada.services.proactive.interactive_agent import decide_interactive_page


@pytest.mark.e2e
@pytest.mark.asyncio
@pytest.mark.parametrize("previous,current,should_update", [
    (
        "使命：减少重复劳动。价值：留出思考时间。",
        "愿景：让工具理解个人习惯。价值：减少重复劳动、留出思考时间。"
        "逻辑：理解个人习惯，才能减少重复劳动并留出思考时间。",
        True,
    ),
    (
        "优先突出速度；准确性是基础保障。",
        "优先突出准确性；速度是基础保障。",
        True,
    ),
    (
        "先验证需求，再决定是否扩展投入。",
        "先扩展投入，再验证需求。",
        True,
    ),
    (
        "# 学习计划\n\n先阅读，再实践。",
        "# 学习计划\n\n先阅读，再实践。",
        False,
    ),
])
async def test_existing_page_reflects_important_content_changes(
    tmp_path, previous, current, should_update
):
    def snapshot(content):
        return {"type": "topic", "id": 1, "title": "个人计划",
                "content": content, "sources": []}

    result = await decide_interactive_page({
        "work_dir": str(tmp_path),
        "before": snapshot(previous),
        "after": snapshot(current),
        "page_data": snapshot(previous),
    })
    assert result["should_update"] is should_update, result["reason"]
