import base64
import json
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.services.proactive.business_services import journal as journal_module
from siada.services.proactive.business_services.journal import (
    CreateImageNote, CreateNote, decode_recording_image,
)
from siada.services.proactive.journal_model_budget import TEXT_BUDGET, JournalModelBudget, image_preview, text_chunks
from siada.services.proactive.models import CAPTURE_IMAGE_BYTES, IMAGE_BYTE_LIMIT, IMPORT_IMAGE_BYTES, ProactiveError
from tests.fixtures.compaction_images import synthetic_images
from tests.services.proactive.test_journal import services, until


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("with_images", [False, True])
async def test_raw_import_skips_recording(services, synthetic_images, monkeypatch, followup, with_images):
    monkeypatch.setattr(journal_module, "get_conf_value", lambda key, default: followup)
    journal = services.journal
    journal.model = AsyncMock()
    fields = {"requestId": "import-original", "content": "# Original", "saveMode": "raw"}
    if with_images:
        fields["content"] += "\n![chart](attachment:0)"
        body = CreateImageNote(**fields, images=[synthetic_images["flat"].read_bytes()])
    else:
        body = CreateNote(**fields)
    receipt = await journal.create(body)
    assert await journal.create(body) == receipt
    assert "runId" not in receipt
    detail = journal.detail(receipt["entry"]["id"])
    assert detail["entry"]["record_type"] == "raw"
    assert detail["entry"]["content"] == fields["content"]
    assert len(detail["images"]) == int(with_images)
    assert detail["recording"] is None
    journal.model.assert_not_awaited()


def test_entry_limits():
    model, limit, count = CreateImageNote, 32_000, 32
    fields = {'requestId': 'size', 'content': 'a' * limit, 'images': ['x'] * count}
    model(**fields)
    with pytest.raises(ValidationError):
        model(**{**fields, 'content': fields['content'] + 'a'})
    with pytest.raises(ValidationError):
        model(**{**fields, 'images': ['x'] * (count + 1)})
    assert len(CreateNote(requestId='text', content='a' * 32_000).content) == 32_000


def test_image_byte_boundary_and_preview_retains_original(synthetic_images, tmp_path):
    original = synthetic_images['flat'].read_bytes()
    full = original.ljust(IMAGE_BYTE_LIMIT, b'\0')
    assert decode_recording_image(full) == ('png', full)
    for count, limit in [(4, CAPTURE_IMAGE_BYTES), (4, IMPORT_IMAGE_BYTES)]:
        prepared, hashes = journal_module._prepare_images([full] * count, limit)
        assert len(prepared) == len(hashes) == count
        with pytest.raises(ProactiveError, match='图片总大小'):
            journal_module._prepare_images([full] * count + [original], limit)
    with pytest.raises(ProactiveError, match='16 MiB'):
        decode_recording_image(full + b'x')
    path = tmp_path / 'large.png'
    Image.new('RGB', (3200, 2400)).save(path)
    original = path.read_bytes()
    preview = image_preview(path, 'image/png')
    with Image.open(BytesIO(base64.b64decode(preview.split(',')[1]))) as image:
        assert image.size == (1536, 1152)
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_binary_submission_persists_every_image_and_batches_model_work(
    services, synthetic_images, monkeypatch,
):
    count = 12
    model = services.journal.model
    batches = []

    async def summarize(batch, route):
        batches.append((batch[0]['first_image_number'], len(batch[0]['images'])))
        return 'evidence'

    monkeypatch.setattr(services.journal, 'summarize_batch', summarize)
    monkeypatch.setattr(journal_module, '_journal_model_route', lambda: ('synthetic', 'fake'))
    app = create_app(locate_public_directory(), 7321, lambda: {}, services.configure_routes)
    path = '/api/entries/with-images'
    data = synthetic_images['flat'].read_bytes()
    metadata = {'requestId': 'budget', 'content': 'a' * 32_000}
    files = [('metadata', (None, json.dumps(metadata)))] + [('images', ('x.png', data, 'image/png'))] * count
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost:7321',
                                 headers={'Origin': 'http://localhost:7321'}) as client:
        receipt = (await client.post(path, files=files)).raise_for_status().json()
        await until(services, receipt['runId'], 'complete')
        entry = receipt['entry']
        assert (await client.get(entry['images'][-1])).content == data
        assert entry['images'][-1].endswith(f'/{count}.png')
        assert batches == [(i + 1, min(8, count - i)) for i in range(0, count, 8)]
        assert all('images' not in messages[0] for _, messages in model.calls)
        repeated = (await client.post(path, files=files)).raise_for_status().json()
        assert repeated['entry']['id'] == entry['id']
        assert (await client.post(path, files=files + files[-1:])).is_error
        assert 'markdownImport' not in services.journal.detail(entry['id'])


@pytest.mark.asyncio
async def test_model_projection_does_not_drop_tail_or_mutate_text(monkeypatch):
    monkeypatch.setattr('siada.services.proactive.journal_model_budget._text_count',
                        lambda model, text: len(text.encode()))
    text = ('测' * 3000 + '\n') * 25 + 'tail'
    chunks = list(text_chunks(text))
    assert ''.join(chunks) == text and all(len(chunk.encode()) < TEXT_BUDGET for chunk in chunks)
    calls = []

    async def summarize(batch, route):
        calls.append(batch[0]['content'])
        return 'tail evidence' if 'tail' in calls[-1] else 'evidence'

    model_budget = JournalModelBudget()
    messages = [{'role': 'user', 'content': text}]
    result = await model_budget.project(messages, ('fake', 'fake'), AsyncMock(), summarize)
    assert 'tail evidence' in result[0]['content']
    assert messages[0]['content'] == text
    assert len(calls) <= len(chunks)


@pytest.mark.asyncio
async def test_failed_image_batch_retries_without_reusing_partial_evidence():
    budget = JournalModelBudget()
    calls = []

    async def load(batch):
        return batch

    async def summarize(batch, route):
        index = batch[0]['first_image_number']
        calls.append(index)
        if calls == [1, 9]:
            raise TimeoutError
        return f'images from {index}'

    messages = [{'role': 'user', 'content': 'note', 'images': [f'img-{i}' for i in range(10)]}]
    with pytest.raises(TimeoutError):
        await budget.project(messages, ('model', 'provider'), load, summarize)
    result = await budget.project(messages, ('model', 'provider'), load, summarize)
    assert result[0]['image_evidence'] == ['images from 1', 'images from 9']
    assert calls == [1, 9, 9] and len(messages[0]['images']) == 10


@pytest.mark.asyncio
async def test_multipart_accepts_large_original_and_enforces_transport_boundary(services, synthetic_images, monkeypatch):
    from siada.agent_hub.proactive.web import app as web

    app = create_app(locate_public_directory(), 7321, lambda: {}, services.configure_routes)
    origin = 'http://localhost:7321'
    data = synthetic_images['flat'].read_bytes().ljust(15 * 1024**2, b'\0')
    files = [('metadata', (None, '{"requestId":"large"}')), ('images', ('large.png', data, 'image/png'))]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        assert (await client.post(web.JOURNAL_IMAGE_CREATE_PATH, files=files)).status_code == 403
        receipt = (await client.post(web.JOURNAL_IMAGE_CREATE_PATH, files=files, headers={'Origin': origin})).raise_for_status().json()
        assert (await client.get(receipt['entry']['images'][0])).content == data
        await until(services, receipt['runId'], 'complete')
        assert (await client.post('/api/entries', files=files, headers={'Origin': origin})).status_code == 415
        monkeypatch.setattr(web, 'CAPTURE_IMAGE_BYTES', 0)
        headers = {'Origin': origin, 'Content-Type': 'multipart/form-data; boundary=budget'}

        async def chunks():
            yield b'--budget\r\nContent-Disposition: form-data; name="images"; filename="x"\r\n\r\n'
            yield b'x' * (1024**2)

        assert (await client.post(web.JOURNAL_IMAGE_CREATE_PATH, headers=headers, content=chunks())).status_code == 413