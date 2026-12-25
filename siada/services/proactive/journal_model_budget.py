"""Request-local projections for journal material; never change the saved originals."""

import asyncio
import base64
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

TEXT_BUDGET = 64_000
IMAGE_BUDGET = 24_000
IMAGE_RESERVE = 3_000
BATCH_SIZE = IMAGE_BUDGET // IMAGE_RESERVE
PREVIEW_EDGE = 1536


def image_preview(path: Path, mime: str) -> str:
    with Image.open(path, formats=('JPEG', 'PNG', 'WEBP')) as image:
        if max(image.size) <= PREVIEW_EDGE and path.stat().st_size <= 1024**2:
            data = path.read_bytes()
        else:
            if image.width * image.height > 64_000_000:
                raise ValueError('Image exceeds the safe pixel budget for model processing')
            image.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.Resampling.LANCZOS)
            preview = ImageOps.exif_transpose(image).convert('RGBA')
            canvas = Image.new('RGB', preview.size, 'white')
            canvas.paste(preview, mask=preview.getchannel('A'))
            output = BytesIO()
            canvas.save(output, 'JPEG', quality=85)
            mime, data = 'image/jpeg', output.getvalue()
    return f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'


def _text_count(model: str, text: str) -> int:
    from siada.agent_hub.context_filter.utils import calculate_tokens

    details = {}
    count = calculate_tokens(model, text, diagnostics=details)
    return len(text.encode()) if details.get('tokenizer_source', '').startswith('char_fallback') else count


def text_chunks(text: str) -> Iterator[str]:
    """Prefer paragraph boundaries and never split a Unicode character."""
    while text:
        size = min(len(text), TEXT_BUDGET - 2048)
        while (byte_count := len(text[:size].encode())) > TEXT_BUDGET - 2048:
            size = max(1, size * (TEXT_BUDGET - 2048) // byte_count)
        if size < len(text):
            split = text.rfind('\n', size // 2, size)
            if split >= 0:
                size = split + 1
        yield text[:size]
        text = text[size:]


class JournalModelBudget:
    def __init__(self) -> None:
        # One daemon/data space owns this bounded cache. Only completed text evidence is cached,
        # never original bytes or failed tasks; concurrent misses are safe to recompute.
        self._evidence: OrderedDict[str, str] = OrderedDict()

    async def project(self, messages: list[dict], route: tuple[str, str],
                      load: Callable[[list[dict]], Awaitable[list[dict]]],
                      summarize: Callable[[list[dict], tuple[str, str]], Awaitable[str]]) -> list[dict]:
        async def text_cost(items: list[dict]) -> int:
            material = json.dumps([{k: v for k, v in item.items() if k != 'images'} for item in items],
                                  separators=(',', ':'), ensure_ascii=False)
            size = len(material.encode())
            # Avoid tokenizing small notes. For large notes count the selected model's text, not image data.
            return size if size <= TEXT_BUDGET else await asyncio.to_thread(_text_count, route[0], material)

        total_text = await text_cost(messages)
        total_images = sum(len(item.get('images', ())) for item in messages)
        if total_text <= TEXT_BUDGET and total_images <= BATCH_SIZE:
            return await load(messages) if total_images else messages

        async def evidence(text: str, refs: list[str], start: int) -> str:
            batch = {'role': 'user', 'content': text, 'first_image_number': start + 1, 'images': refs}
            key = hashlib.sha256(json.dumps([route, batch], ensure_ascii=False).encode()).hexdigest()
            if key not in self._evidence:
                result = await summarize(await load([batch]) if refs else [batch], route)
                if not result.strip() or len(result.encode()) > 8192:
                    raise ValueError('Invalid journal evidence size')
                self._evidence[key] = result
                if len(self._evidence) > 128:
                    self._evidence.popitem(last=False)
            self._evidence.move_to_end(key)
            return self._evidence[key]

        projected = []
        for item in messages:
            current = dict(item)
            refs = current.pop('images', [])
            text = current['content']
            if total_text > TEXT_BUDGET and len(text.encode()) > TEXT_BUDGET // len(messages):
                current['content'] = '\n'.join([await evidence(chunk, [], 0) for chunk in text_chunks(text)])
            if refs:
                positions = {}
                for match in re.finditer(r'\]\(attachment:(0|[1-9][0-9]?)(?=[)\s])', text):
                    positions.setdefault(int(match[1]), match.start())
                captions = []
                for i in range(0, len(refs), BATCH_SIZE):
                    excerpts = []
                    for index, offset in positions.items():
                        if i <= index < i + BATCH_SIZE:
                            excerpts.append(text[max(0, offset - 180):offset + 180])
                    context = '\n'.join(excerpts)[:6000] or current['content'][:6000]
                    captions.append(await evidence(context, refs[i:i + BATCH_SIZE], i))
                current['image_evidence'] = captions
            projected.append(current)
        # Captions and follow-ups also consume the final text budget. Keep all roles and refuse
        # an unhelpful reduction instead of silently omitting the end of the user's note.
        while await text_cost(projected) > TEXT_BUDGET:
            current = max(projected, key=lambda item: len(json.dumps(item, ensure_ascii=False).encode()))
            material = json.dumps({'content': current['content'], 'images': current.pop('image_evidence', [])},
                                  ensure_ascii=False)
            reduced = '\n'.join([await evidence(chunk, [], 0) for chunk in text_chunks(material)])
            if len(reduced.encode()) >= len(material.encode()) // 2:
                raise ValueError('Could not reduce journal evidence to its input budget')
            current['content'] = reduced
        return projected