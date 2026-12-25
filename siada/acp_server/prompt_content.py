"""Translate inline ACP attachments into inputs owned by the current turn."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from acp import RequestError
from acp.schema import EmbeddedResourceContentBlock, ImageContentBlock, TextResourceContents
from openai.types.responses import ResponseInputImageParam, ResponseInputTextParam

MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 12 * 1024 * 1024
MAX_INLINE_TEXT_BYTES = 256 * 1024
STDIO_FRAME_LIMIT = 20 * 1024 * 1024
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
DOCUMENT_SUFFIXES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}

Attachment = ImageContentBlock | EmbeddedResourceContentBlock
InputPart = ResponseInputImageParam | ResponseInputTextParam


@dataclass(frozen=True, slots=True)
class AcpPrompt:
    text: str
    attachments: list[InputPart]


def _decode(data: str, remaining: int) -> bytes:
    if len(data) > ((remaining + 2) // 3) * 4:
        raise RequestError(-32602, "ACP attachments exceed 12 MiB per message")
    try:
        result = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error) as error:
        raise RequestError(-32602, "Invalid base64 in ACP attachment") from error
    if not result:
        raise RequestError(-32602, "ACP attachment is empty")
    if len(result) > remaining:
        raise RequestError(-32602, "ACP attachments exceed 12 MiB per message")
    return result


def _display_name(uri: str) -> str:
    try:
        return unquote(PurePosixPath(urlsplit(uri).path).name)[:240] or "attachment"
    except ValueError:
        return "attachment"


def _stage_attachments(blocks: list[Attachment], cleanup: ExitStack) -> list[InputPart]:
    """Stage binary documents for Siada's local read_file tool during this turn."""
    if len(blocks) > MAX_ATTACHMENTS:
        raise RequestError(-32602, "ACP accepts up to 10 attachments per message")
    parts: list[InputPart] = []
    folder: Path | None = None
    remaining = MAX_ATTACHMENT_BYTES
    text_remaining = MAX_INLINE_TEXT_BYTES
    for index, block in enumerate(blocks, start=1):
        if isinstance(block, ImageContentBlock):
            if block.mime_type not in IMAGE_TYPES:
                raise RequestError(-32602, "Unsupported ACP image format")
            remaining -= len(_decode(block.data, remaining))
            parts.append({
                "type": "input_image", "detail": "auto",
                "image_url": f"data:{block.mime_type};base64,{block.data}",
            })
            continue
        resource = block.resource
        name = json.dumps(_display_name(resource.uri), ensure_ascii=False)
        if isinstance(resource, TextResourceContents):
            text_remaining -= len(resource.text.encode("utf-8"))
            if text_remaining < 0:
                raise RequestError(-32602, "ACP text attachments exceed 256 KiB per message")
            parts.append({"type": "input_text", "text": f"Attached text file {name}\n{resource.text}"})
            continue
        suffix = DOCUMENT_SUFFIXES.get(resource.mime_type)
        if suffix is None:
            raise RequestError(-32602, "Unsupported ACP document format")
        data = _decode(resource.blob, remaining)
        remaining -= len(data)
        if folder is None:
            folder = Path(cleanup.enter_context(TemporaryDirectory(prefix="siada-acp-attachments-"))).resolve()
        target = folder / f"attachment-{index}{suffix}"
        target.write_bytes(data)
        parts.append({"type": "input_text", "text": f"Attached file {name} is available at {target}. Use a local file tool to read it."})
    return parts


def _prepare_attachments(blocks: list[Attachment]) -> tuple[list[InputPart], ExitStack]:
    with ExitStack() as cleanup:
        parts = _stage_attachments(blocks, cleanup)
        return parts, cleanup.pop_all()


async def prepare_attachments(blocks: list[Attachment]) -> tuple[list[InputPart], ExitStack]:
    """Transfer cleanup ownership only after staging has finished."""
    job = asyncio.get_running_loop().run_in_executor(None, _prepare_attachments, blocks)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        def discard(completed: asyncio.Future) -> None:
            if not completed.cancelled() and completed.exception() is None:
                completed.result()[1].close()

        job.add_done_callback(discard)
        raise