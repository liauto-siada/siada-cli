"""Journal admission, durable recording phases and publication.

Run input retains a recovery copy of admitted messages. JSONL is reconciled
before any model call or snapshot, so an interrupted append is retryable.
Models run outside storage locks. Each publication checks the input sequence
and original source contents again in the transaction that publishes it.
"""

import asyncio
import base64
import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from pydantic import Field, ValidationError

from siada.config.conf_store import get_conf_value
from siada.services.proactive.business_services.journal_listing import application_links, list_entries
from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService, JournalSQL
from siada.services.proactive.models import (
    Entry, NoteAttachment, PositiveID, ProactiveError, StrictModel,
    CAPTURE_IMAGE_BYTES, CAPTURE_IMAGE_LIMIT, CAPTURE_TEXT_LIMIT, IMAGE_BYTE_LIMIT,
    IMPORT_TEXT_LIMIT,
    check_time, encode, identity, now,
)
from siada.services.proactive.runtime import RunContext, RunOutput, ProactiveRunRuntime
from siada.services.proactive.journal_model_budget import BATCH_SIZE, TEXT_BUDGET, JournalModelBudget, image_preview
from siada.services.proactive.files import RECORDING_IMAGE_ROUTE, RECORDING_IMAGE_TYPES
from siada.services.proactive.storage import BusinessTransaction
from siada.services.proactive.production_logging import production_event
from siada.foundation.log_context import log_scope
from siada.services.proactive.journal_prompts import (
    get_journal_decision_criteria, get_journal_decision_instructions,
    get_journal_image_instruction, journal_batch_evidence_instructions, journal_input, journal_system_instructions,
)

logger = logging.getLogger("siada.daemon.proactive.journal")

REVIEWS_WITH_SOURCES = JournalSQL(
    sqlite="SELECT id,source_review_ids FROM reviews WHERE json_array_length(source_review_ids)>0 ORDER BY start_date,id",
    mysql="SELECT id,source_review_ids FROM reviews WHERE json_length(source_review_ids)>0 ORDER BY start_date,id",
)

NOTE_PREVIEW_TYPES = {
    "image": {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp", "image/avif"},
    "audio": {"audio/ogg", "audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4", "audio/webm", "audio/aac"},
}

if TYPE_CHECKING:
    from siada.services.proactive.production import ProductionEngine


class Decision(StrictModel):
    needsQuestion: bool


class InformationDecision(StrictModel):
    hasEnoughInformation: bool


QUESTION_MAX_LENGTH = 2000


class Question(StrictModel):
    question: str = Field(max_length=QUESTION_MAX_LENGTH)


class EventTime(StrictModel):
    occurred_time: str | None


class Summary(EventTime):
    content: str = Field(min_length=1, max_length=10000)


class CreateNote(StrictModel):
    requestId: str
    saveMode: Literal["raw"] | None = None
    content: str = Field(min_length=1, max_length=CAPTURE_TEXT_LIMIT)
    important: bool = False
    important_meaning: str = Field(default="", max_length=10000)
    occurred_time: str | None = None


class CreateImageNote(CreateNote):
    content: str = Field(default="", max_length=CAPTURE_TEXT_LIMIT)
    images: list[str | bytes] = Field(min_length=1, max_length=CAPTURE_IMAGE_LIMIT)


def decode_recording_image(value: str | bytes) -> tuple[str, bytes]:
    declared = None
    if isinstance(value, bytes):
        data = value
    else:
        header, _, encoded = value.partition(",")
        if len(encoded) > 4 * ((IMAGE_BYTE_LIMIT + 2) // 3):
            raise ProactiveError("image_too_large", "单张图片不能超过 16 MiB。")
        declared = header
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            data = b""
    matches = {
        "png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpg": data.startswith(b"\xff\xd8\xff"),
        "webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    extension = next((key for key, valid in matches.items() if valid), None)
    if not extension or declared not in (None, f"data:{RECORDING_IMAGE_TYPES[extension]};base64"):
        raise ProactiveError("invalid_image", "请选择有效的 PNG、JPEG 或 WebP 图片。")
    if len(data) > IMAGE_BYTE_LIMIT:
        raise ProactiveError("image_too_large", "单张图片不能超过 16 MiB。")
    return extension, data


def _prepare_images(values: list[str | bytes], limit: int) -> tuple[list[tuple[str, bytes]], list[str]]:
    images, hashes = [], []
    total = 0
    for value in values:
        extension, data = decode_recording_image(value)
        total += len(data)
        if total > limit:
            raise ProactiveError("image_too_large", f"图片总大小不能超过 {limit // 1024**2} MiB。")
        hashes.append(hashlib.sha256(data).hexdigest())
        images.append((extension, data))
    return images, hashes


class EditNote(StrictModel):
    content: str | None = Field(default=None, min_length=1, max_length=IMPORT_TEXT_LIMIT)
    tags: list[str] | None = None
    occurred_time: str | None = None
    important: bool | None = None
    important_meaning: str | None = Field(default=None, max_length=10000)


class ResaveNote(StrictModel):
    content: str = Field(min_length=1, max_length=IMPORT_TEXT_LIMIT)
    important: bool = False


class Answer(StrictModel):
    requestId: str
    interactionId: str
    inputSequence: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=10000)


class RunCommand(StrictModel):
    requestId: str
    inputSequence: int = Field(ge=1)


class OrganizeNotes(StrictModel):
    requestId: str
    sourceIds: list[PositiveID] = Field(default_factory=list, max_length=50)
    supplement: str = Field(default="", max_length=10000)


class Meaning(StrictModel):
    important: bool
    important_meaning: str = Field(max_length=10000)


INFORMATION_THRESHOLD = 0.3
RECENT_RECORD_LIMIT = 20
MAX_QUESTIONS = 5


async def configured_model(
    stage: str, messages: list[dict], current_time: str,
    *, recent_records: list[dict] | None = None,
    on_question_preview: Callable[[str], None] | None = None,
) -> dict:
    """Route recording stages to the decision model, agent, or time inference."""
    if stage in {"question", "summary"}:
        from siada.services.proactive.journal_followup_agent import run_journal_followup_agent

        model, provider = _journal_model_route()
        return await run_journal_followup_agent(
            stage, messages, current_time, model=model, provider=provider, recent_records=recent_records,
            on_question_preview=on_question_preview,
        )
    if stage != "deciding":
        return await _general_model(stage, messages, current_time, recent_records=recent_records)
    if any(item.get("images") for item in messages):
        result = InformationDecision.model_validate(
            await _general_model(stage, messages, current_time, recent_records=recent_records)
        )
        return {"needsQuestion": not result.hasEnoughInformation}
    from siada.provider.decision_model import decision_completion
    from siada.provider.decision.logging import decision_log_scope

    fallback_used = False

    async def fallback() -> dict:
        nonlocal fallback_used
        fallback_used = True
        result = InformationDecision.model_validate(
            await _general_model(stage, messages, current_time, recent_records=recent_records)
        )
        return {"hasEnoughInformation": {"type": "noul", "noul": float(result.hasEnoughInformation)}}

    with decision_log_scope() as decision_id:
        answers = await decision_completion(
            {"current_local_time": current_time, "messages": messages},
            {"hasEnoughInformation": {
                "type": "noul",
                "instructions": get_journal_decision_instructions(recent_records),
                "criteria": get_journal_decision_criteria(),
            }},
            fallback=fallback,
        )
        has_enough_information = answers["hasEnoughInformation"]["noul"] >= INFORMATION_THRESHOLD
        needs_question = not has_enough_information
        logger.info("[decision] journal_result id=%s source=%s needs_question=%s threshold=%s",
                    decision_id, "general" if fallback_used else "dedicated",
                    str(needs_question).lower(), INFORMATION_THRESHOLD)
        return {"needsQuestion": needs_question}


def _journal_model_route() -> tuple[str, str]:
    from siada.config.conf_store import get_conf_section
    from siada.models.model_run_config import ModelRunConfig
    from siada.provider.provider_factory import get_provider

    config = get_conf_section("llm_config")
    defaults = ModelRunConfig.get_default_config()
    model = config.get("model") or defaults.model_name
    provider = config.get("provider")
    if not provider:
        provider = defaults.provider or "default"
        try:
            get_provider(provider)
        except ValueError:
            # Public builds can omit the optional internal default provider.
            provider = "default"
    return model, provider


async def _general_model(
    stage: str, messages: list[dict], current_time: str,
    *, recent_records: list[dict] | None = None,
) -> dict:
    """Run a fallback decision or infer event time for an ordinary note."""
    from siada.provider.one_shot import one_shot_completion, extract_response_text
    from siada.provider.fast_llm import fast_completion

    instructions = journal_system_instructions(stage, recent_records)
    prompt = journal_input(messages, current_time)
    if stage == "deciding" and isinstance(prompt, str):
        response = await fast_completion(
            prompt, system_instructions=instructions, agent_name="JournalDecision", timeout=25,
        )
    else:
        model, provider = _journal_model_route()
        if isinstance(prompt, list):
            instructions += "\n" + get_journal_image_instruction()
        response = await one_shot_completion(
            prompt, model=model, provider=provider,
            system_instructions=instructions,
            agent_name="JournalDecision" if stage == "deciding" else "JournalRecording",
            timeout=25 if stage == "deciding" else 120,
        )
    text = extract_response_text(response).strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


def message(role: str, content: str, sequence: int) -> dict:
    return {"sequence": sequence, "role": role, "content": content, "created_at": now()}


def reached_question_limit(messages: list[dict]) -> bool:
    return sum(item["role"] == "assistant" for item in messages) >= MAX_QUESTIONS


class JournalService:
    def __init__(self, runtime: ProactiveRunRuntime, model=None) -> None:
        self.runtime, self.storage = runtime, runtime.storage
        self.model = model if model is not None else self.model_with_background
        self.model_budget = JournalModelBudget()
        self._tasks: dict[str, asyncio.Task] = {}
        self.production: "ProductionEngine | None" = None
        runtime.register("recording", self.generate)

    async def model_with_background(
        self, phase: str, messages: list[dict], current_time: str,
        *, on_question_preview: Callable[[str], None] | None = None, excluded_entry_ids: tuple[int, ...] = (),
    ) -> dict:
        """Refresh shared history for decisions and feedback without changing current messages."""
        recent_records = (
            await self.runtime.read(self.load_recent_records, excluded_entry_ids)
            if phase in {"deciding", "question"} else None
        )
        return await configured_model(
            phase, messages, current_time, recent_records=recent_records,
            on_question_preview=on_question_preview,
        )

    def load_recent_records(self, excluded_entry_ids: tuple[int, ...] = ()) -> list[dict]:
        """Use full saved conversations for logs with feedback, otherwise log content."""
        with self.storage.read_files():
            records = []
            remaining = TEXT_BUDGET
            pending = self.storage.pending_entry_ids()
            for entry in self.storage.list("entries", limit=min(200, RECENT_RECORD_LIMIT + len(pending))):
                if entry["id"] in excluded_entry_ids or (entry["images"] and entry["id"] in pending):
                    continue
                record = {key: entry[key] for key in ("id", "create_time", "occurred_time")}
                messages = []
                if path := entry["recording_session_path"]:
                    with self.storage.transaction(write=False) as db:
                        messages = (db.recording(entry["id"])["messages"] if isinstance(db, CloudJournalDBService)
                                    else self.storage.read_recording(path))
                if (not any(item.get("images") for item in messages)
                        and any(item["role"] == "assistant" for item in messages)):
                    record["messages"] = messages
                else:
                    record["content"] = entry["content"]
                size = len(encode(record).encode())
                if size > remaining:
                    continue
                remaining -= size
                records.append(record)
                if len(records) == RECENT_RECORD_LIMIT:
                    break
            return records

    def load_model_images(self, messages: list[dict]) -> list[dict]:
        loaded = []
        for item in messages:
            if not item.get("images"):
                loaded.append(item)
                continue
            images = []
            for image in item["images"]:
                if image.startswith(RECORDING_IMAGE_ROUTE):
                    path, mime = self.storage.files.recording_image_path(image.removeprefix(RECORDING_IMAGE_ROUTE))
                    image = image_preview(path, mime)
                images.append(image)
            loaded.append({**item, "images": images})
        return loaded

    async def summarize_batch(self, batch: list[dict], route: tuple[str, str]) -> str:
        from siada.provider.one_shot import extract_response_text, one_shot_completion

        result = await one_shot_completion(journal_input(batch, now()), model=route[0], provider=route[1],
                                           system_instructions=journal_batch_evidence_instructions(),
                                           agent_name="JournalRecording", max_tokens=1200, timeout=60)
        return extract_response_text(result)

    async def close(self) -> None:
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def owned(self, key: str, operation):
        """HTTP disconnects do not cancel admitted decisions or writes."""
        if key not in self._tasks:
            task = asyncio.create_task(operation())
            self._tasks[key] = task
            def finished(done):
                self._tasks.pop(key, None)
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
        return await asyncio.shield(self._tasks[key])

    async def call_model(
        self, phase: str, messages: list[dict], *,
        on_question_preview: Callable[[str], None] | None = None,
        excluded_entry_ids: tuple[int, ...] = (),
    ):
        # Keep the existing raw-note run phase compatible with saved/UI state.
        # Its model task now infers event time only.
        if phase == "tags":
            phase = "time"
        # Count saved questions so retries and continued conversations share the cap.
        if phase == "deciding" and reached_question_limit(messages):
            return {"needsQuestion": False}
        schema = {"deciding": Decision, "question": Question, "time": EventTime, "summary": Summary}[phase]
        try:
            needs_projection = (sum(len(item.get('images', ())) for item in messages) > BATCH_SIZE
                                or sum(len(item['content'].encode()) for item in messages) > TEXT_BUDGET)
            if needs_projection:
                async with asyncio.timeout(300):
                    messages = await self.model_budget.project(
                        messages, _journal_model_route(), lambda batch: self.runtime.read(self.load_model_images, batch),
                        self.summarize_batch,
                    )
            async with asyncio.timeout(30 if phase == "deciding" else 120):
                if any(image.startswith(RECORDING_IMAGE_ROUTE)
                       for item in messages for image in item.get("images", [])):
                    messages = await self.runtime.read(self.load_model_images, messages)
                if self.model == self.model_with_background:
                    output = await self.model(
                        phase, messages, now(), on_question_preview=on_question_preview,
                        excluded_entry_ids=excluded_entry_ids,
                    )
                else:
                    output = await self.model(phase, messages, now())
                if phase == "question" and "content" in output:
                    schema = Summary
                result = schema.model_validate(output)
            if isinstance(result, EventTime):
                check_time(result.occurred_time)
            if isinstance(result, Question):
                result.question = result.question.strip()
            return result.model_dump()
        except TimeoutError as exc:
            raise ProactiveError("decision_timeout" if phase == "deciding" else "generation_timeout",
                                "模型处理超时，已保存内容可重试。", 504) from exc
        except ProactiveError:
            raise
        except Exception as exc:
            logger.warning("Journal model stage failed stage=%s error_type=%s", phase, type(exc).__name__)
            raise ProactiveError("model_failed", "模型处理未完成，请重试。", 503) from exc

    def receipt(self, request_id: str, operation: str, payload: dict) -> dict | None:
        identity(request_id)
        old = self.storage.request_record(request_id)
        if old is None:
            return None
        if old["operation"] != operation or old["payload"] != encode(payload):
            raise ProactiveError("request_conflict", "请求身份已用于其他内容。", 409)
        return old["result"]

    def _create_text_entry(self, tx: BusinessTransaction, values: dict) -> dict:
        db = tx.journal_db
        if not isinstance(db, CloudJournalDBService):
            return tx.create("entries", values)
        entry = self.storage._validate(db, "entries", values)
        path = entry.pop("recording_session_path")
        archive = None
        if path:
            archive = {"messages": self.storage.read_recording(path), "sourceIds": self.storage.files.read_sources(path)}
        return self.storage._decode(db.create_entry(entry, archive), "entries")

    async def create(self, body: CreateNote) -> dict:
        payload = body.model_dump(exclude={"images", "saveMode"})
        values = {key: value for key, value in payload.items() if key != "requestId"}
        direct = body.saveMode == "raw"
        if direct:
            payload["saveMode"] = body.saveMode
        image_urls = body.images if isinstance(body, CreateImageNote) else []
        images, hashes = await self.runtime.read(_prepare_images, image_urls, CAPTURE_IMAGE_BYTES) if image_urls else ([], [])
        if not body.content.strip() and not images:
            raise ProactiveError("invalid_content", "记录内容不能为空。")
        if images:
            payload["imageHashes"] = hashes
        else:
            Entry.model_validate(values)
        async def operation():
            old = await self.runtime.read(self.receipt, body.requestId, "journal_create", payload)
            if old:
                return old if direct else {**old, "recordingRunId": old["runId"]}
            messages = [message("user", body.content, 1)]
            capture_first = bool(images)
            needs = False
            if not capture_first and not direct:
                followup_enabled = await self.runtime.read(get_conf_value, "journal.followup_before_save", False)
                if followup_enabled is True:
                    needs = (await self.call_model("deciding", messages))["needsQuestion"]
            session_id = str(uuid.uuid4()) if needs or capture_first else None
            phase = "deciding" if capture_first else "question" if needs else "tags"
            run_input = {"phase": phase, "needsQuestion": needs,
                         "sessionId": session_id, "messages": messages,
                         "sourceIds": [], "sourceContents": [],
                         "entryMetadata": {key: payload[key] for key in
                                           ("important", "important_meaning", "occurred_time")}}
            def command(tx):
                entry_values = values
                cloud_capture = capture_first and isinstance(tx.journal_db, CloudJournalDBService)
                if capture_first and not (direct and cloud_capture):
                    references = []
                    for index, (extension, data) in enumerate(images, 1):
                        reference = f"{session_id}/{index}.{extension}"
                        self.storage.files.save_recording_image(reference, data)
                        references.append(RECORDING_IMAGE_ROUTE + reference)
                    if references:
                        run_input["messages"] = [{**messages[0], "images": references}]
                    run_input["imageCapture"] = True
                    entry_values = {**values, "content": body.content if body.content.strip() else "图片记录",
                                    "images": references}
                elif needs:
                    return {"entry": None, "needsQuestion": needs}
                if cloud_capture:
                    entry_id = tx.journal_db.save_capture("POST", "/entries/import", {
                        **values, "requestId": body.requestId, "content": entry_values["content"],
                        "create_time": now(),
                        "images": [base64.b64encode(data).decode("ascii") for _, data in images],
                    })
                    entry = tx.get("entries", entry_id)
                    entry["images"] = tx.journal_db.image_urls(entry_id, entry["images"])
                else:
                    entry = tx.create("entries", entry_values) if capture_first else self._create_text_entry(tx, entry_values)
                run_input.update(sourceIds=[entry["id"]], sourceContents=[entry["content"]])
                return {"entry": entry, "needsQuestion": needs}
            try:
                result = await self.runtime.submit(
                    body.requestId, "journal_create", payload, command, run_kind=None if direct else "recording",
                    scope=str(uuid.uuid4()), run_input=run_input,
                )
            except Exception:
                if images:
                    # This submission owns a fresh UUID; no other submission writes these files.
                    def discard_uncommitted():
                        if self.storage.request_record(body.requestId) is None:
                            for index, (extension, _) in enumerate(images, 1):
                                path, _ = self.storage.files.recording_image_path(
                                    f"{session_id}/{index}.{extension}", exists=False)
                                path.unlink(missing_ok=True)
                    await self.runtime.call(discard_uncommitted)
                raise
            if direct:
                return result
            if result["entry"]:
                production_event("record_saved", entry_ids=[result["entry"]["id"]],
                                 run_id=result["runId"], request_id=body.requestId,
                                 record_type=result["entry"]["record_type"],
                                 production_ready=False, next_phase="deciding" if images else "time")
            if needs:
                await self.runtime.call(self.sync_messages, result["runId"], 1)
            return {**result, "recordingRunId": result["runId"]}
        # Include payload in the live key so identity conflicts still reach storage.
        with log_scope(request_id=body.requestId, agent="Journal"):
            return await self.owned("create:" + encode(payload), operation)

    async def save_raw_note(
        self, request_id: str, content: str, attachment: NoteAttachment | None = None,
    ) -> int:
        """Save the capture without starting a recording or a model run."""
        return await self.runtime.call(self._save_raw_note, request_id, content, attachment)

    def _save_raw_note(self, request_id: str, content: str, attachment: NoteAttachment | None) -> int:
        identity(request_id)
        if not content.strip():
            raise ProactiveError("invalid_content", "记录内容不能为空。")
        with self.storage.transaction() as db:
            old_id = db.scalar("SELECT entry_id FROM captured_notes WHERE request_id=?", (request_id,))
            if old_id is not None:
                return old_id
            entry = BusinessTransaction(self.storage, db).create("entries", {"content": content})
            media = ("text", None, None, None)
            if attachment is not None:
                safe_types = NOTE_PREVIEW_TYPES.get(attachment.kind, set())
                media_type = attachment.media_type if attachment.media_type in safe_types else "application/octet-stream"
                media = (attachment.kind, attachment.name, media_type, attachment.data)
            db.write(
                "INSERT INTO captured_notes(entry_id,request_id,kind,name,media_type,data) VALUES (?,?,?,?,?,?)",
                (entry["id"], request_id, *media),
            )
            return entry["id"]

    def note_attachment(self, entry_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            cloud = isinstance(db, CloudJournalDBService)
            row = db.note_attachment(entry_id) if cloud else db.one(
                "SELECT name,media_type,data FROM captured_notes WHERE entry_id=? AND data IS NOT NULL",
                (entry_id,),
            )
            if row is None:
                raise ProactiveError("attachment_not_found", "这条记录没有附件。", 404)
            if cloud and row["media_type"] not in NOTE_PREVIEW_TYPES.get(row["kind"], set()):
                row["media_type"] = "application/octet-stream"
            return row

    def cloud_image(self, entry_id: int, image_id: str) -> tuple[bytes, str]:
        with self.storage.transaction(write=False) as db:
            if isinstance(db, CloudJournalDBService):
                data = db.download_image(entry_id, image_id)
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return data, "image/png"
                if data.startswith(b"\xff\xd8\xff"):
                    return data, "image/jpeg"
                if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                    return data, "image/webp"
        raise ProactiveError("image_not_found", "找不到记录图片。", 404)

    def checked_run(
        self, db: JournalDBService, run_id: str, sequence: int | None = None,
        *, allow_time_refresh: bool = False,
    ) -> tuple[dict, list[dict]]:
        run = self.storage._run(db, run_id)
        if run["kind"] != "recording":
            raise ProactiveError("invalid_run", "这不是记录整理运行。", 409)
        source_ids = run["input"]["sourceIds"]
        source_contents = run["input"]["sourceContents"]
        sources = [self.storage._get(db, "entries", item) for item in source_ids]
        continuation_id = run["input"].get("continuationEntryId")
        if continuation_id is not None:
            continuation = self.storage._get(db, "entries", continuation_id)
            if continuation["content"] != run["input"]["continuationContent"]:
                raise ProactiveError("input_conflict", "原文已修改，请重新整理。", 409)
        if sequence is not None and sequence != run["input_sequence"]:
            raise ProactiveError("input_conflict", "整理输入已变化，请刷新后重试。", 409)
        can_refresh = (
            allow_time_refresh
            and (run["input"].get("imageCapture") or (
                run["input"]["phase"] == "tags" and run["input"]["sessionId"] is None
            ))
            and len(sources) == 1 and sources[0]["record_type"] == "raw"
        )
        if [item["content"] for item in sources] != source_contents and not can_refresh:
            raise ProactiveError("input_conflict", "原文已修改，请重新整理。", 409)
        return run, sources

    async def organize(self, entry_id: int, body: OrganizeNotes) -> dict:
        payload = {"entryId": entry_id, **body.model_dump()}
        async def operation():
            old = await self.runtime.read(self.receipt, body.requestId, "journal_organize", payload)
            if old:
                return {**old, "recordingRunId": old["runId"]}
            detail = await self.runtime.read(self.detail, entry_id)
            ids = list(dict.fromkeys(body.sourceIds or [
                item["id"] for item in detail["sources"] if not item.get("deleted")
            ]))
            previous = detail["recording"]
            session_only = (
                not body.sourceIds and not detail["sources"]
                and detail["entry"]["record_type"] == "organized" and previous
                and previous["status"] == "complete" and not previous["sourceIds"]
            )
            if not ids and not session_only:
                raise ProactiveError("missing_source", "整理来源已删除。", 409)
            sources = [await self.runtime.read(self.storage.get, "entries", item) for item in ids]
            if any(source["record_type"] != "raw" for source in sources):
                raise ProactiveError("invalid_source", "请选择原始记录作为整理来源。")
            messages = (previous["messages"] if previous and previous["phase"] != "tags"
                        and previous["sourceContents"] == [s["content"] for s in sources]
                        and previous["sourceIds"] == ids else [
                            {**message("user", source["content"], index + 1),
                             **({"images": source["images"]} if source["images"] else {})}
                            for index, source in enumerate(sources)
                        ])
            if body.supplement.strip():
                messages = [*messages, message("user", body.supplement, len(messages) + 1)]
            # A new session captures later additions without mutating old snapshots.
            decision = await self.call_model("deciding", messages)
            run_input = {"sourceIds": ids, "sourceContents": [s["content"] for s in sources],
                         "phase": "question" if decision["needsQuestion"] else "summary",
                         "sessionId": str(uuid.uuid4()), "messages": messages, **decision,
                         "entryMetadata": {key: detail["entry"][key] for key in
                                           ("important", "important_meaning", "occurred_time")}}
            if session_only:
                run_input.update(continuationEntryId=entry_id, continuationContent=detail["entry"]["content"])
            def command(tx):
                if session_only and tx.get("entries", entry_id)["content"] != detail["entry"]["content"]:
                    raise ProactiveError("input_conflict", "原文已变化。", 409)
                for source in sources:
                    if tx.get("entries", source["id"])["content"] != source["content"]:
                        raise ProactiveError("input_conflict", "原文已变化。", 409)
                return {"entry": tx.get("entries", entry_id), **decision}
            result = await self.runtime.submit(
                body.requestId, "journal_organize", payload, command,
                run_kind="recording", scope=f"entry-{ids[0] if ids else entry_id}", run_input=run_input,
            )
            await self.runtime.call(self.sync_messages, result["runId"], 1)
            return {**result, "recordingRunId": result["runId"]}
        return await self.owned("organize:" + encode(payload), operation)

    def sync_messages(self, run_id: str, sequence: int) -> list[dict]:
        with self.storage.write_files():
            with self.storage.transaction(write=False) as db:
                run, _ = self.checked_run(db, run_id, sequence)
            inputs = run["input"]
            if inputs["sessionId"] is None:
                return inputs["messages"]
            path = self.storage.files.session_path(inputs["sessionId"])
            saved = self.storage.read_recording(path) if path.exists() else []
            messages = inputs["messages"]
            if len(saved) > len(messages) or any(
                a["role"] != b["role"] or a["content"] != b["content"] or a.get("images") != b.get("images")
                for a, b in zip(saved, messages)
            ):
                raise ProactiveError("corrupt_recording", "整理会话与已接纳输入不一致。", 409)
            for item in messages[len(saved):]:
                image_fields = {"images": item["images"]} if "images" in item else {}
                self.storage.append_recording(
                    inputs["sessionId"], item["role"], item["content"], item["sequence"], **image_fields,
                )
            return self.storage.read_recording(path)

    def save_question(self, run_id: str, sequence: int, question: str) -> None:
        with self.storage.transaction() as db:
            run, _ = self.checked_run(db, run_id, sequence)
            if run["status"] != "running":
                raise ProactiveError("input_conflict", "整理已停止。", 409)
            inputs = run["input"]
            if inputs["messages"][-1]["role"] != "assistant" and question in [
                m["content"] for m in inputs["messages"] if m["role"] == "assistant"
            ]:
                raise ProactiveError("repeated_question", "模型重复了已提出的问题，请重试。", 409)
            if inputs["messages"][-1]["role"] != "assistant":
                inputs["messages"].append(message("assistant", question, len(inputs["messages"]) + 1))
            interaction = {"interactionId": str(uuid.uuid4()), "prompt": question}
            self.storage.update_run(run_id, input=inputs)
        self.sync_messages(run_id, sequence)
        self.storage.require_input(run_id, sequence, interaction)

    def advance_phase(self, run_id: str, sequence: int, previous: str, phase: str) -> None:
        with self.storage.transaction() as db:
            run, _ = self.checked_run(db, run_id, sequence)
            if run["status"] != "running" or run["input"]["phase"] != previous:
                raise ProactiveError("input_conflict", "整理已停止。", 409)
            inputs = run["input"]
            inputs.update(phase=phase, needsQuestion=phase == "question")
            self.storage.update_run(run_id, input=inputs)

    async def generate(self, context: RunContext) -> RunOutput | None:
        run_id, sequence = context.run["run_id"], context.run["input_sequence"]
        try:
            messages = await self.runtime.call(self.sync_messages, run_id, sequence)
        except (OSError, sqlite3.Error) as exc:
            raise ProactiveError("recording_storage_failed", "会话文件保存未完成，请重试。", 503) from exc
        phase = context.run["input"]["phase"]
        context.log_details["phase"] = phase
        inputs = context.run["input"]
        image_capture = inputs.get("imageCapture", False)
        excluded_entry_ids = tuple(inputs["sourceIds"]) if image_capture else ()
        if phase == "deciding":
            if not image_capture:
                # A retry normalizes pending decisions left by older versions.
                raise ProactiveError("decision_required", "请重试已保存的回答。", 409)
            decision = await self.call_model("deciding", messages, excluded_entry_ids=excluded_entry_ids)
            phase = "question" if decision["needsQuestion"] else "summary"
            await self.runtime.call(self.advance_phase, run_id, sequence, "deciding", phase)
        context.log_details["phase"] = phase
        save_as_raw = (
            phase in {"question", "summary"}
            and len(messages) == 1
            and messages[0]["role"] == "user"
            and not messages[0].get("images")
            and not inputs["sourceIds"]
            and not inputs.get("continuationEntryId")
        )
        model_phase = "time" if save_as_raw and phase == "summary" else phase

        def publish_question_preview(text: str) -> None:
            self.runtime.events.publish(run_id, {
                "type": "recording.question_preview", "runId": run_id,
                "inputSequence": sequence, "text": text,
            })

        output = ({"question": messages[-1]["content"]}
                  if phase == "question" and messages[-1]["role"] == "assistant"
                  else await self.call_model(
                      model_phase, messages,
                      excluded_entry_ids=excluded_entry_ids,
                      on_question_preview=publish_question_preview if phase == "question" else None,
                  ))
        if phase == "question":
            if output.get("question"):
                await self.runtime.call(self.save_question, run_id, sequence, output["question"])
                return None
            await self.runtime.call(self.advance_phase, run_id, sequence, "question", "summary")
            phase = "summary"
            context.log_details["phase"] = phase
            if "content" not in output:
                output = await self.call_model("time" if save_as_raw else phase, messages)
        snapshot = None
        try:
            if phase == "summary" and not save_as_raw:
                snapshot = await self.runtime.call(self.storage.snapshot_recording, context.run["input"]["sessionId"])
                await self.runtime.call(self.storage.files.save_sources, snapshot, [] if image_capture else inputs["sourceIds"])
            def publish(tx):
                run, sources = self.checked_run(tx.journal_db, run_id, sequence)
                if phase == "tags":
                    entry = tx.update("entries", sources[0]["id"], {
                        "occurred_time": sources[0]["occurred_time"] or output["occurred_time"],
                    })
                elif save_as_raw:
                    metadata = run["input"]["entryMetadata"]
                    entry = self._create_text_entry(tx, {
                        **metadata, "record_type": "raw", "content": messages[0]["content"],
                        "occurred_time": metadata["occurred_time"] or output["occurred_time"],
                    })
                else:
                    metadata = sources[0] if sources else run["input"]["entryMetadata"]
                    values = {
                        "record_type": "organized",
                        "content": (sources[0]["content"] if image_capture and run["input"].get("keepEditedContent")
                                    else output["content"]),
                        "recording_session_path": str(snapshot),
                        "occurred_time": (metadata["occurred_time"] or output["occurred_time"]
                                          if len(sources) <= 1 else output["occurred_time"]),
                        "important": metadata["important"], "important_meaning": metadata["important_meaning"],
                    }
                    if image_capture and isinstance(tx.journal_db, CloudJournalDBService):
                        entry_id = sources[0]["id"]
                        local_images = inputs["messages"][0].get("images", [])
                        archive = self.storage.read_recording(snapshot)
                        for item in archive:
                            if "images" in item:
                                item["images"] = [local_images.index(url) for url in item["images"]]
                        tx.journal_db.save_capture("PUT", f"/entries/{entry_id}/recording", {
                            "archive": {"messages": archive, "sourceIds": []}, "content": values["content"],
                            "occurred_time": values["occurred_time"], "expectedContent": sources[0]["content"],
                        })
                        entry = tx.get("entries", entry_id)
                        entry["images"] = tx.journal_db.image_urls(entry_id, entry["images"])
                    elif image_capture:
                        entry = tx.organize_image_note(sources[0]["id"], values)
                    else:
                        entry = self._create_text_entry(tx, values)
                return {"entry": entry, "sourceIds": [] if image_capture else [item["id"] for item in sources],
                        "snapshotPath": str(snapshot) if snapshot else None}
            saved = await self.runtime.call(self.storage.complete_run, run_id, sequence, {}, publish)
            entry = saved["result"]["entry"]
            production_event("record_available", saved, entry_ids=[entry["id"]],
                             record_type=entry["record_type"], tag_count=len(entry["tags"]),
                             dispatch_source="direct")
            await self.dispatch_production(entry, previous_content=saved["input"].get("previousContent"))
            self.runtime.notify(saved, "recording.updated")
            return RunOutput(saved["result"])
        finally:
            if snapshot:
                await self.runtime.call(self.storage.release_snapshot, snapshot, internal=True)

    def snapshot(self, run_id: str) -> dict:
        run = self.storage.run(run_id)
        if run["kind"] != "recording":
            raise ProactiveError("invalid_run", "这不是记录整理运行。", 409)
        return self._snapshot_run(run)

    @staticmethod
    def _snapshot_run(run: dict, *, include_history: bool = True) -> dict:
        phase = run["input"]["phase"]
        status = {"input_required": "awaiting", "succeeded": "complete"}.get(run["status"])
        if phase == "deciding" and not run["input"].get("imageCapture"):
            status = "error"
        if status is None:
            status = "error" if run["status"] in {"failed", "interrupted", "cancelled"} else (
                "summarizing" if phase == "summary" else "checking")
        summary = {"recordingRunId": run["run_id"], "inputSequence": run["input_sequence"],
                   "status": status, "phase": phase}
        if not include_history:
            return {**summary, "messages": []}
        published_image = status == "complete" and run["input"].get("imageCapture")
        return {**summary, "requestId": run["request_id"],
                "sourceIds": [] if published_image else run["input"]["sourceIds"],
                "sourceContents": [] if published_image else run["input"]["sourceContents"],
                "needsQuestion": run["input"]["needsQuestion"],
                "messages": run["input"]["messages"], "question": run["interaction"],
                "entryMetadata": run["input"].get("entryMetadata", {}),
                "result": run["result"], "error": run["error"]}

    def admit_command(self, run_id: str, body: Answer | RunCommand, action: str) -> dict:
        payload = {"runId": run_id, **body.model_dump()}
        def command(tx):
            run, sources = self.checked_run(
                tx.journal_db, run_id, body.inputSequence, allow_time_refresh=action == "retry",
            )
            inputs = run["input"]
            if action == "answer":
                if (run["status"] != "input_required" or not run["interaction"]
                        or run["interaction"]["interactionId"] != body.interactionId):
                    raise ProactiveError("input_conflict", "该问题已不再等待回答。", 409)
                inputs["messages"].append(message("user", body.answer, len(inputs["messages"]) + 1))
            elif action == "finish":
                if not inputs["sessionId"] or run["status"] not in {
                    "queued", "running", "input_required", "failed", "interrupted",
                }:
                    raise ProactiveError("input_conflict", "当前整理不能结束。", 409)
                inputs.update(phase="summary", needsQuestion=False)
            else:
                if run["status"] not in {"failed", "interrupted", "input_required"}:
                    raise ProactiveError("input_conflict", "当前整理不能重试。", 409)
                if run["status"] == "input_required" and inputs["phase"] != "deciding":
                    return {"runId": run_id, "answerSaved": False}
                if inputs["phase"] == "tags":
                    # Retry event time against current words in the same admission
                    # transaction. The new sequence still rejects older outputs.
                    inputs["sourceContents"] = [sources[0]["content"]]
                    inputs["messages"] = [{
                        **inputs["messages"][0], "content": sources[0]["content"],
                    }]
                elif inputs.get("imageCapture") and inputs["sourceContents"] != [sources[0]["content"]]:
                    inputs.update(sourceContents=[sources[0]["content"]], sessionId=str(uuid.uuid4()),
                                  phase="deciding", needsQuestion=False)
                    inputs["messages"] = [{**inputs["messages"][0], "content": sources[0]["content"]}]
            if action == "answer" or (inputs["phase"] == "deciding" and not inputs.get("imageCapture")):
                needs_feedback = not reached_question_limit(inputs["messages"])
                inputs.update(phase="question" if needs_feedback else "summary", needsQuestion=needs_feedback)
            self.storage.update_run(run_id, input=inputs, status="queued",
                                    input_sequence=run["input_sequence"] + 1, interaction=None, error=None)
            return {"runId": run_id, "answerSaved": action == "answer"}
        return self.storage.submit(body.requestId, f"journal_{action}", payload, command)

    async def command(self, run_id: str, body: Answer | RunCommand, action: str) -> dict:
        async def operation():
            receipt = await self.runtime.call(self.admit_command, run_id, body, action)
            self.runtime._wakeup.set()
            saved = await self.runtime.read(self.snapshot, run_id)
            if action == "finish":
                self.runtime.cancel_stale_input(run_id, saved["inputSequence"])
            self.runtime.notify(await self.runtime.read(self.storage.run, run_id), "recording.updated")
            return {**receipt, **saved}
        return await self.owned(f"{action}:" + encode({"runId": run_id, **body.model_dump()}), operation)

    def edit(self, entry_id: int, changes: dict) -> dict:
        result, _, _, _ = self._save_edit(entry_id, changes)
        return result

    def _save_edit(
        self, entry_id: int, changes: dict, *, resubmit: bool = False,
    ) -> tuple[dict, str, bool, dict | None]:
        superseded = None
        with self.storage.transaction() as db:
            previous = self.storage._get(db, "entries", entry_id)
            if len(changes.get("content") or "") > CAPTURE_TEXT_LIMIT and not db.scalar(
                "SELECT 1 FROM markdown_imports WHERE entry_id=?", (entry_id,),
            ):
                raise ProactiveError("invalid_content", "首页记录最多 32,000 字符。")
            entry = self.storage._update(db, "entries", entry_id, changes)
            source_changed = any(entry[key] != previous[key] for key in set(changes) & {
                "content", "tags", "occurred_time",
            })
            if resubmit and source_changed:
                db.write(
                    """UPDATE entries SET application_generation_status='pending',application_generation_available_at=0
                       WHERE id=? AND application_generation_status<>'generating'""", (entry_id,),
                )
            pending = resubmit and entry_id in self.storage.pending_entry_ids()
            if source_changed or pending:
                for run in self.storage.run_records():
                    inputs, status = run["input"], run["status"]
                    if run["kind"] != "recording" or (
                        entry_id not in inputs.get("sourceIds", []) and inputs.get("continuationEntryId") != entry_id
                    ):
                        continue
                    active = status in {"queued", "running", "input_required"}
                    sequence = run["input_sequence"] + 1
                    if pending and status != "succeeded" and inputs.get("imageCapture"):
                        inputs["sourceContents"] = [entry["content"]]
                        if entry["content"] != previous["content"]:
                            # Keep the image conversation intact and publish the user's edited body.
                            inputs.setdefault("previousContent", previous["content"])
                            inputs["keepEditedContent"] = True
                        if active:
                            self.storage.update_run(run["run_id"], input=inputs)
                        else:
                            self.storage.update_run(run["run_id"], input=inputs, status="queued",
                                                    input_sequence=sequence, error=None, interaction=None)
                    elif pending and status != "succeeded" and inputs["phase"] == "tags":
                        inputs.setdefault("previousContent", previous["content"])
                        if active and not source_changed:
                            self.storage.update_run(run["run_id"], input=inputs)
                        else:
                            inputs.update(sourceContents=[entry["content"]], messages=[
                                {**inputs["messages"][0], "content": entry["content"]},
                            ])
                            queued = self.storage.update_run(run["run_id"], input=inputs, status="queued",
                                                              input_sequence=sequence, error=None, interaction=None)
                            if status == "running":
                                superseded = queued
                    elif source_changed and active:
                        self.storage.update_run(run["run_id"], status="interrupted", error="entry_edited",
                                                input_sequence=sequence)
        return self.detail(entry_id), previous["content"], pending, superseded

    async def resave(self, entry_id: int, changes: dict) -> dict:
        return await self.owned(f"resave:{entry_id}:" + encode(changes), lambda: self._resave(entry_id, changes))

    async def _resave(self, entry_id: int, changes: dict) -> dict:
        result, previous_content, pending, superseded = await self.runtime.call(
            self._save_edit, entry_id, changes, resubmit=True,
        )
        if superseded:
            self.runtime.cancel_stale_input(superseded["run_id"], superseded["input_sequence"])
        if pending:
            self.runtime._wakeup.set()
        if result["recording"] and result["recording"]["recordingRunId"]:
            self.runtime.notify(await self.runtime.read(
                self.storage.run, result["recording"]["recordingRunId"],
            ))
        if pending:
            # Finalizing the recording dispatches production with the final entry.
            result["production_status"] = "awaiting_recording"
        else:
            accepted = await self.dispatch_production(result["entry"], previous_content=previous_content)
            result["production_status"] = "accepted" if accepted else "unavailable"
        return result

    async def dispatch_production(self, entry: dict, *, previous_content: str | None = None) -> bool:
        if self.production is None:
            return False
        try:
            content = {"type": "user_note", "content": [entry]}
            if previous_content is not None:
                content["previous_content"] = previous_content
            await self.production.trigger("record_persisted", encode(content))
        except Exception:
            # A dispatch failure leaves the already committed entry available for resubmission.
            logger.exception("Could not dispatch application production entry_id=%s", entry["id"])
            return False
        return True

    def references(self, entry_id: int) -> dict:
        """List direct application references and aggregate review dependencies."""
        with self.storage.transaction(write=False) as db:
            self.storage._get(db, "entries", entry_id)
            references, _ = application_links(self.storage, db, [entry_id])
            return {"entry_id": entry_id, "items": references[entry_id]}

    def linked_todos(self, entry_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            self.storage._get(db, "entries", entry_id)
            todos: dict[int, list[dict]] = {}
            _, direct = application_links(self.storage, db, [entry_id], todos=todos, goals_and_todos_only=True)
            return {"goal": direct[entry_id].get("goal"), "todos": todos.get(entry_id, [])}

    def _source_entries(self, db: JournalDBService, entry: dict, source_ids: list[int]) -> list[dict]:
        sources = []
        for source_id in dict.fromkeys(source_ids):
            if source_id == entry["id"]:
                sources.append(dict(entry))
                continue
            row = db.one("SELECT * FROM entries WHERE id=?", (source_id,)) if source_id > 0 else None
            sources.append(self.storage._decode(row, "entries") if row else {"id": source_id, "deleted": True})
        return sources

    def detail(self, entry_id: int) -> dict:
        def relevant(run):
            if run["kind"] != "recording":
                return False
            if ((run["result"] or {}).get("entry", {}).get("id") == entry_id
                    or run["input"].get("continuationEntryId") == entry_id
                    or entry_id in run["input"].get("sourceIds", [])):
                return True
            receipt = self.storage.request_record(run["request_id"])
            return bool(receipt and (receipt["result"].get("entry") or {}).get("id") == entry_id)
        with self.storage.transaction(write=False) as db:
            row = db.one("SELECT * FROM entries WHERE id=?", (self.storage._id(entry_id),))
            if row is None:
                raise ProactiveError("object_not_found", "The requested business object does not exist.", 404)
            entry = self.storage._decode(row, "entries")
            application_generation_status = row.get("application_generation_status")
            imported = db.one("SELECT original,image_refs FROM markdown_imports WHERE entry_id=?", (entry_id,))
            runs = [run for run in reversed(self.storage.run_records()) if relevant(run)]
            path = entry["recording_session_path"]
            cloud_recording = (
                db.recording(entry_id, include_attachment=True) if path and isinstance(db, CloudJournalDBService) else None
            )
            if cloud_recording is not None:
                source_ids = cloud_recording["sourceIds"]
            else:
                source_ids = self.storage.files.read_sources(path) if path else [entry_id]
            sources = self._source_entries(db, entry, source_ids)
            todos: dict[int, list[dict]] = {}
            references, direct = application_links(self.storage, db, [entry_id], todos=todos)
            associations = {kind: direct[entry_id].get(kind) for kind in ("goal", "topic", "review")}
            cloud = isinstance(db, CloudJournalDBService)
            if cloud:
                entry["images"] = db.image_urls(entry_id, entry["images"])
                if cloud_recording is not None and "attachment" in cloud_recording:
                    attachment = cloud_recording["attachment"]
                else:
                    attachment = db.note_attachment(entry_id, metadata=True)
            else:
                attachment = db.one(
                    "SELECT kind,name,media_type FROM captured_notes WHERE entry_id=? AND kind<>'text'",
                    (entry_id,),
                )
            archived = cloud_recording["messages"] if cloud_recording is not None else (
                self.storage.read_recording(path) if path else []
            )
        recording = self._snapshot_run(runs[0]) if runs else None
        images = entry["images"]
        if cloud and recording:
            inputs = runs[0]["input"]
            if recording["status"] == "complete" and cloud_recording is not None:
                recording["messages"] = cloud_recording["messages"]
            elif images and inputs.get("imageCapture") and inputs["sourceIds"] == [entry_id]:
                # Capture uploads the first message's images in this exact order.
                local_images = inputs["messages"][0].get("images", [])
                if len(local_images) == len(images) and len(set(local_images)) == len(images):
                    urls = dict(zip(local_images, images, strict=True))
                    recording["messages"] = [
                        {**item, "images": [urls.get(url, url) for url in item["images"]]}
                        if "images" in item else item for item in recording["messages"]
                    ]
        if not images:
            images = list(dict.fromkeys(url for item in archived for url in item.get("images", [])))
        if recording is None and entry["recording_session_path"]:
            recording = {"recordingRunId": None, "requestId": None, "inputSequence": 1, "status": "complete",
                         "sourceIds": source_ids, "sourceContents": [m["content"] for m in archived[:len(source_ids)]],
                         "phase": "summary", "needsQuestion": False, "messages": archived, "question": None,
                         "entryMetadata": {key: entry[key] for key in ("important", "important_meaning", "occurred_time")},
                         "result": {"entry": entry, "sourceIds": source_ids}, "error": None}
        result = {"entry": entry, "images": images, "sources": sources, **associations, "recording": recording,
                  "linked_todos": todos.get(entry_id, []),
                  "application_references": references[entry_id],
                  "application_generation_status": application_generation_status}
        if path and runs:
            result["recording_history"] = archived
        if attachment is not None:
            result["attachment"] = attachment
        if imported:
            result["markdownImport"] = {"content": imported["original"], "imageRefs": json.loads(imported["image_refs"])}
        return result

    def result_entry(self, tx: BusinessTransaction, content: str, occurred_time: str | None) -> dict:
        """Save an explicitly submitted result without model-dependent completion."""
        return tx.create("entries", Entry(content=content, occurred_time=occurred_time).model_dump())

    def recording(self, entry_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            entry = self.storage._get(db, "entries", entry_id)
            path = entry["recording_session_path"]
            if path and isinstance(db, CloudJournalDBService):
                archive = db.recording(entry_id)
                source_ids, messages = archive["sourceIds"], archive["messages"]
            elif path:
                source_ids = self.storage.files.read_sources(path)
                messages = self.storage.read_recording(path)
            else:
                source_ids, messages = [entry_id], []
            sources = self._source_entries(db, entry, source_ids)
        return {"messages": messages, "sources": sources, "hasRecording": path is not None}

    def listing(self, *, limit: int = 50, offset: int = 0, tag: str | None = None,
                important: bool | None = None, start: str | None = None, end: str | None = None,
                time_field: str = "create_time", search: str | None = None,
                topic_id: int | None = None, summarized_only: bool = False,
                unlinked_only: bool = False) -> dict:
        return list_entries(
            self, limit=limit, offset=offset, tag=tag, important=important, start=start, end=end,
            time_field=time_field, search=search, topic_id=topic_id, summarized_only=summarized_only,
            unlinked_only=unlinked_only,
        )

    def calendar(self, month: str, *, time_field: str = "create_time") -> dict:
        if time_field not in {"create_time", "occurred_time"}:
            raise ProactiveError("invalid_query", "无效的时间筛选。")
        try:
            parsed = datetime.strptime(month + "-01", "%Y-%m-%d")
            if parsed.strftime("%Y-%m") != month:
                raise ValueError()
        except ValueError as exc:
            raise ProactiveError("invalid_query", "无效的月份。") from exc
        with self.storage.transaction(write=False) as db:
            days = {row["day"]: row["total"] for row in db.all(
                f"""SELECT substr({time_field},1,10) AS day,count(*) AS total FROM entries
                    WHERE substr({time_field},1,7)=? GROUP BY 1""", (month,))}
        return {"month": month, "days": days}