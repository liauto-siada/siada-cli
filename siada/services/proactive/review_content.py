"""Review prose validation and conversion of retired card content."""

import re

from siada.services.proactive.models import ProactiveError, source_id

MARKDOWN_MAX_BYTES = 524288


def validate_content(content: str, source_ids: set[int]) -> None:
    if not isinstance(content, str) or not content.strip() or "\x00" in content:
        raise ProactiveError("invalid_review_content", "回顾正文必须是非空 Markdown 文本。")
    if len(content.encode("utf-8")) > MARKDOWN_MAX_BYTES:
        raise ProactiveError("invalid_review_content", "回顾正文超过大小限制。")
    for match in re.finditer(r"#journal/([^\s)<>\"']+)", content):
        if source_id(match[1]) not in source_ids:
            raise ProactiveError("unknown_source", "正文原文链接必须属于回顾来源。")


def legacy_card_markdown(card: dict) -> str:
    """Preserve supported legacy text without retaining a rendering protocol."""
    parts = [f"## {card['title']}", card["summary"]]
    for block in card["blocks"]:
        parts.append(f"### {block['heading']}")
        kind = block["type"]
        if kind == "text":
            parts.append(block["text"])
        elif kind == "quote":
            parts.append("\n".join(f"> {line}" for line in block["text"].split("\n")))
            if block.get("attribution"):
                parts.append(block["attribution"])
        elif kind == "comparison":
            parts.extend((f"**{block['beforeLabel']}**\n\n{block['before']}",
                          f"**{block['afterLabel']}**\n\n{block['after']}"))
        elif kind == "list":
            parts.append("\n".join(
                f"{index + 1 if block.get('ordered') else '-'}{'.' if block.get('ordered') else ''} {item}"
                for index, item in enumerate(block["items"])))
        elif kind == "timeline":
            parts.append("\n".join(f"- {item['label']}：{item['text']}" for item in block["items"]))
        elif kind == "table":
            def row(values):
                return "| " + " | ".join(str(v).replace("|", r"\|").replace("\n", " ") for v in values) + " |"
            parts.append("\n".join([row(block["columns"]), row(["---"] * len(block["columns"])),
                                    *(row(values) for values in block["rows"])]))
        else:
            raise ProactiveError("unsupported_legacy_content", "无法迁移未知的旧区块类型。", 409)
    parts.extend(f"[原文](#journal/{value})" for value in card.get("sourceIds", []))
    return "\n\n".join(parts)


def legacy_review_markdown(cards: list[dict]) -> str:
    # Source-free cards were service-computed completion and statistics snapshots.
    prose = [legacy_card_markdown(card) for card in cards if card.get("sourceIds")]
    return "\n\n".join(prose) if prose else "本期完成行动与统计见下方清单。"