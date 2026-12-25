"""Journal and infrastructure routes on the shared V3 runtime."""

import asyncio
import json
import logging
import sqlite3
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import FastAPI, Path as PathParam, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.responses import Response
from pydantic import Field
from starlette.datastructures import UploadFile

from siada.agent_hub.proactive.web.app import JOURNAL_IMAGE_CREATE_PATH
from siada.services.proactive.files import RECORDING_IMAGE_ROUTE
from siada.services.proactive.models import (
    CAPTURE_IMAGE_BYTES, CAPTURE_IMAGE_LIMIT, IMAGE_BYTE_LIMIT,
    NoteAttachment, ProactiveError, SQLITE_MAX_ID, StrictModel, identity,
)
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.journal import (
    JournalService, CreateImageNote, CreateNote, EditNote, ResaveNote, Answer, RunCommand, Meaning, OrganizeNotes,
)
from siada.services.proactive.business_services.goals import (
    CARD_TODO_PAGE_SIZE, GoalService, GoalCreate, GoalEdit, DeleteObject, ProgressCreate, ProgressEdit,
    GoalLink, Evidence, PlanEdit, TodoCollaboration, TodoCollaborationRecall,
)
from siada.services.proactive.business_services.production import generation_statuses
from siada.services.proactive.business_services.topics import (
    TopicService, TopicCreate, TopicEdit, TopicContentEdit, TopicLink, TopicPreviewBatch, TopicSupplement,
)
from siada.services.proactive.business_services.user_messages import UserMessageService
from siada.services.proactive.journal_search import JournalSearchService
from siada.services.proactive.tags import TagLink, TagName, TagService
from siada.services.proactive.production import ProductionEngine
from siada.services.proactive.production_logging import production_event
from siada.services.proactive.reviews import (
    ReviewService, ReviewEdit, ReviewLink, ReviewGenerate, DailyReviewGenerate,
)
from siada.services.proactive.todo_completion import CompletedRun, TodoCompletionService
from siada.services.proactive.interactive_pages import InteractivePages, page_document

logger = logging.getLogger("siada.daemon.proactive.http")


class MessageReadRequest(StrictModel):
    """Mark-read takes an empty JSON object."""


class TopicExportSnapshot(StrictModel):
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1)


class RunResponse(StrictModel):
    requestId: str
    interactionId: str
    inputSequence: int = Field(ge=1)
    answer: str = Field(min_length=1, max_length=10000)


class CancelRequest(StrictModel):
    pass


class QuickNote(StrictModel):
    requestId: str
    content: str = Field(min_length=1, max_length=10000)


async def _image_submission(request: Request) -> CreateImageNote:
    try:
        if request.headers['content-type'].split(';')[0].strip().lower() == 'application/json':
            return CreateImageNote.model_validate(await request.json())
        async with request.form(max_files=CAPTURE_IMAGE_LIMIT,
                                max_fields=1, max_part_size=1024**2) as form:
            metadata = form.get('metadata')
            if not isinstance(metadata, str) or set(form) - {'metadata', 'images'}:
                raise ValueError('Invalid image submission')
            body = json.loads(metadata)
            if not isinstance(body, dict) or 'images' in body:
                raise ValueError('Invalid metadata')
            files = form.getlist('images')
            if any(not isinstance(f, UploadFile) or not f.size or f.size > IMAGE_BYTE_LIMIT for f in files):
                raise ProactiveError('invalid_image', '图片不能为空，单张最多 16 MiB。')
            if sum(f.size for f in files) > CAPTURE_IMAGE_BYTES:
                raise ProactiveError('image_too_large', '图片总大小超过限制。')
            return CreateImageNote.model_validate({**body, 'images': [await f.read() for f in files]})
    except ValueError as exc:
        raise ProactiveError('invalid_request', '记录内容或附件无效。') from exc


class ProactiveWebServices:
    def __init__(self, data_root: Path, *, enable_cloud: bool = False) -> None:
        self.data_root = data_root
        self._enable_cloud = enable_cloud
        self.runtime: ProactiveRunRuntime | None = None
        self.journal: JournalService | None = None
        self.goals: GoalService | None = None
        self.topics: TopicService | None = None
        self.journal_search: JournalSearchService | None = None
        self.production: ProductionEngine | None = None
        self.reviews: ReviewService | None = None
        self.todo_completion: TodoCompletionService | None = None
        self.interactive_pages: InteractivePages | None = None

    async def initialize(self) -> None:
        # Construct inside the owner loop. No providers or mutable execution
        # contexts are borrowed from the daemon's scheduler or IM loops.
        self.runtime = ProactiveRunRuntime(ProactiveStorage(self.data_root, enable_cloud=self._enable_cloud))
        await self.runtime.initialize()
        self.journal = JournalService(self.runtime)
        self.goals = GoalService(self.runtime.storage, self.journal)
        self.topics = TopicService(self.runtime.storage)
        self.journal_search = JournalSearchService(self.runtime.storage, self.topics, self.goals)
        self.production = ProductionEngine(self.runtime, self.goals)
        self.reviews = self.production.reviews
        self.todo_completion = TodoCompletionService(self.runtime, self.goals)
        self.interactive_pages = InteractivePages(self.runtime)
        await self.runtime.call(self.interactive_pages.initialize, internal=True)
        self.topics._has_local_page = self.interactive_pages.has_local_page
        self.reviews._has_local_page = self.interactive_pages.has_local_page

    def start(self) -> None:
        self.runtime.start()
        self.production.start(recover_pending=True)
        self.todo_completion.start()
        self.interactive_pages.start()

    async def save_raw_note(self, request_id: str, content: str, attachment: NoteAttachment | None) -> int:
        return await self.journal.save_raw_note(request_id, content, attachment)

    async def close(self) -> None:
        if self.runtime is not None:
            if self.todo_completion is not None:
                await self.todo_completion.close()
            if self.interactive_pages is not None:
                await self.interactive_pages.close()
            if self.production is not None:
                await self.production.close()
            if self.journal is not None:
                await self.journal.close()
            await self.runtime.close()

    def configure_routes(self, app: FastAPI) -> None:
        runtime = self.runtime
        journal = self.journal
        goals = self.goals
        tags = TagService(runtime.storage)
        messages = UserMessageService(runtime.storage)

        @app.get("/api/journal/messages/unread-count")
        async def message_unread_count():
            return await runtime.read(messages.unread_count)

        @app.get("/api/journal/messages")
        async def list_messages(
            message_filter: Literal["all", "unread"] = Query(default="all", alias="filter"),
            limit: int = Query(default=20, ge=1, le=100),
            cursor: str | None = Query(default=None, min_length=1, max_length=128),
        ):
            return await runtime.read(messages.listing, message_filter, limit, cursor)

        @app.put("/api/journal/messages/{message_id}/read")
        async def mark_message_read(
            body: MessageReadRequest, message_id: int = PathParam(ge=1, le=SQLITE_MAX_ID),
        ):
            return await runtime.call(messages.mark_read, message_id)

        @app.get("/api/journal/tags")
        async def journal_tags(
            application_type: str | None = Query(default=None, alias="type"),
            application_id: int | None = Query(default=None, alias="id", ge=1, le=2**63 - 1),
        ):
            if (application_type is None) != (application_id is None):
                raise ProactiveError("invalid_tag_target", "Provide both type and id, or neither.")
            if application_type is None:
                return await runtime.read(tags.execute, {"operation": "list"})
            return await runtime.read(tags.application_tags, application_type, application_id)

        @app.post("/api/journal/tags", status_code=201)
        async def create_journal_tag(body: TagName):
            return await runtime.call(tags.execute, {"operation": "create", "name": body.name})

        @app.get("/api/journal/tags/{tag_id}/applications")
        async def journal_tag_applications(tag_id: int):
            return await runtime.read(tags.execute, {"operation": "applications", "id": tag_id})

        @app.post("/api/journal/tag-relations")
        @app.delete("/api/journal/tag-relations")
        async def journal_tag_relation(body: TagLink, request: Request):
            operation = "unlink" if request.method == "DELETE" else "link"
            return await runtime.call(tags.execute, {"operation": operation, **body.model_dump()})

        @app.post("/api/todo-completion-runs", status_code=202)
        async def submit_todo_completion(body: CompletedRun):
            return self.todo_completion.submit(body)

        @app.get("/api/todo-completion-runs/{run_id}")
        async def todo_completion_status(run_id: str):
            return self.todo_completion.status(run_id)

        @app.get("/api/interactive-pages/{kind}/{object_id}/{version}/{asset:path}")
        async def interactive_asset(kind: str, object_id: int, version: str, asset: str):
            content, media_type, sources = await runtime.read(
                self.interactive_pages.asset, kind, object_id, version, asset)
            if asset == "index.html":
                content = page_document(content, version, sources)
            return Response(content, media_type=media_type)

        @app.get("/api/journal/search")
        async def search_journal(
            object_type: str = Query(default="entry", alias="type"),
            queries: list[str] | None = Query(default=None, alias="query"),
            limit: int = Query(default=10, ge=1, le=200), offset: int = Query(default=0, ge=0),
            start: str | None = None, end: str | None = None,
            tag: str | None = None, important: bool | None = None,
            time_field: str | None = None, lifecycle: str | None = None, category: str | None = None,
        ):
            return await runtime.read(
                self.journal_search.listing, object_type=object_type, queries=queries,
                limit=limit, offset=offset, start=start, end=end, tag=tag, important=important,
                time_field=time_field, lifecycle=lifecycle, category=category,
            )

        @app.get("/api/journal/mentions")
        async def journal_mentions(
            query: str = Query(default="", max_length=256),
            offset: int = Query(default=0, ge=0, le=100_000),
        ):
            from siada.services.composer_mentions import journal_candidates

            return await runtime.read(journal_candidates, self.journal_search, query, offset)

        @app.get("/api/journal/mentions/{kind}/{identity}")
        async def journal_mention_record(kind: Literal["entry", "goal", "topic", "todo"], identity: int):
            return await runtime.read(self.journal_search.mention_record, kind, identity)

        @app.get("/api/daily-plan")
        async def daily_plan(day: date = Query(alias="date")):
            return await runtime.read(goals.daily_plan, day)

        @app.get("/api/reviews")
        async def reviews(review_type: str | None = None, start_date: str | None = None,
                          limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)):
            return await runtime.read(self.reviews.listing, review_type, start_date, limit, offset)

        @app.get("/api/reviews/daily/by-date")
        async def daily_review(day: str = Query(alias="date")):
            return await runtime.read(self.reviews.daily_detail, day)

        @app.get("/api/reviews/daily/dates")
        async def daily_review_dates(start_date: str, end_date: str):
            return await runtime.read(self.reviews.daily_dates, start_date, end_date)

        @app.get("/api/reviews/generation-sources")
        async def review_generation_sources(review_type: str, date: str):
            return await runtime.read(self.reviews.generation_sources, review_type, date)

        @app.post("/api/reviews/generate")
        async def generate_review(body: ReviewGenerate):
            return await self.production.generate_review(body)

        @app.post("/api/reviews/daily/generate")
        async def generate_daily_review(body: DailyReviewGenerate):
            return await self.production.generate_review(body)

        @app.post("/api/reviews/generation-runs", status_code=202)
        async def submit_review_generation(body: DailyReviewGenerate | ReviewGenerate):
            try:
                return await self.production.submit_review(body)
            except ProactiveError as exc:
                if exc.code != "generation_running":
                    raise
                kind = "daily" if isinstance(body, DailyReviewGenerate) else body.review_type
                return self.production.latest_review_run(kind, body.date)

        @app.get("/api/reviews/generation-runs")
        async def review_generation_status(review_type: str, date: str):
            result = {"run": self.production.latest_review_run(review_type, date)}
            page = self.interactive_pages.automatic_review_status(review_type, date)
            if page:
                result["automatic_page"] = page
            return result

        @app.get("/api/reviews/generation-runs/{run_id}")
        async def review_generation_run(run_id: str):
            return self.production.review_run(run_id)

        @app.post("/api/reviews/generation-runs/{run_id}/retry", status_code=202)
        async def retry_review_generation(run_id: str):
            self.production.review_run(run_id)
            await self.production.retry(run_id)
            return self.production.review_run(run_id)

        @app.get("/api/reviews/{review_id}")
        async def review_detail(review_id: int):
            return await runtime.read(self.reviews.detail, review_id)

        @app.patch("/api/reviews/{review_id}")
        async def edit_review(review_id: int, body: ReviewEdit):
            return await runtime.call(self.reviews.edit, review_id, body)

        @app.post("/api/reviews/{review_id}/interactive-page", status_code=202)
        async def regenerate_review_page(review_id: int):
            return await runtime.call(self.interactive_pages.request_regeneration, review_id, "review")

        @app.get("/api/reviews/{review_id}/interactive-page")
        async def review_page_status(review_id: int):
            result = await runtime.read(self.interactive_pages.regeneration_status, review_id, "review")
            return {**result, "review": await runtime.read(self.reviews.detail, review_id)}

        @app.post("/api/entries/{entry_id}/review-link")
        @app.delete("/api/entries/{entry_id}/review-link")
        async def review_link(entry_id: int, body: ReviewLink, request: Request):
            if (request.method == "DELETE") != (body.review_id is None):
                raise ProactiveError("invalid_review", "关联与解除的回顾 ID 无效。")
            await runtime.call(self.reviews.link, entry_id, body)
            return await runtime.read(journal.detail, entry_id)

        @app.get("/api/topics")
        async def topic_list():
            return await runtime.read(self.topics.listing)

        @app.get("/api/topics/navigation")
        async def topic_navigation():
            return await runtime.read(self.topics.navigation)

        @app.post("/api/topics/previews")
        async def topic_previews(body: TopicPreviewBatch):
            return await runtime.read(self.topics.previews, body)

        @app.post("/api/topics", status_code=201)
        async def create_topic(body: TopicCreate):
            return await runtime.call(self.topics.create, body)

        @app.get("/api/topics/{topic_id}")
        async def topic_detail(topic_id: int):
            return await runtime.read(self.topics.detail, topic_id)

        @app.patch("/api/topics/{topic_id}")
        async def edit_topic(topic_id: int, body: TopicEdit):
            result = await runtime.call(self.topics.edit, topic_id, body)
            return result

        @app.delete("/api/topics/{topic_id}")
        async def delete_topic(topic_id: int):
            await runtime.call(runtime.storage.delete, "topics", topic_id)
            return {"deletedId": topic_id}

        @app.get("/api/topics/{topic_id}/content")
        async def topic_content(topic_id: int):
            return await runtime.read(self.topics.content, topic_id)

        @app.get("/api/topics/{topic_id}/reading")
        async def topic_reading(
            topic_id: int, view: Literal["auto", "text"] = "auto", include_tags: bool = True,
        ):
            return await runtime.read(self.topics.reading, topic_id, view, include_tags)

        @app.get("/api/topics/{topic_id}/sources")
        async def topic_sources(topic_id: int):
            return await runtime.read(self.topics.source_ids, topic_id)

        @app.post("/api/topics/{topic_id}/feishu-export-prompt")
        async def topic_export_prompt(topic_id: int, body: TopicExportSnapshot):
            from siada.services.proactive.journal_prompts import feishu_export_task

            layout = await runtime.read(self.interactive_pages.topic_export_layout, topic_id)
            return {"prompt": feishu_export_task(topic_id, body.title, body.content, layout)}

        @app.get("/api/topics/{topic_id}/preview")
        async def topic_preview(topic_id: int):
            return await runtime.read(self.topics.preview, topic_id)

        @app.put("/api/topics/{topic_id}/content")
        async def save_topic_content(topic_id: int, body: TopicContentEdit):
            return await runtime.call(self.topics.save_content, topic_id, body)

        @app.post("/api/topics/{topic_id}/interactive-page", status_code=202)
        async def regenerate_topic_page(topic_id: int):
            return await runtime.call(self.interactive_pages.request_regeneration, topic_id)

        @app.get("/api/topics/{topic_id}/interactive-page")
        async def topic_page_status(topic_id: int, status_only: bool = False):
            result = await runtime.read(self.interactive_pages.regeneration_status, topic_id)
            if status_only:
                return result
            return {**result, "content": await runtime.read(self.topics.content, topic_id)}

        @app.post("/api/topics/{topic_id}/supplements", status_code=202)
        async def supplement_topic(topic_id: int, body: TopicSupplement):
            return await self.production.submit_topic_supplement(topic_id, body)

        @app.get("/api/topics/{topic_id}/supplements")
        async def topic_supplements(topic_id: int, status_only: bool = False):
            current = None if status_only else await runtime.read(self.topics.content, topic_id)
            items = self.production.topic_supplement_runs(topic_id)
            active = any(item["status"] in {"queued", "running"} for item in items)
            # Only the latest committed topic needs a presentation. Earlier queue
            # items may have been superseded before their page was generated.
            latest_saved = next((item for item in reversed(items) if item["status"] == "succeeded"), None)
            if status_only:
                if latest_saved and not active:
                    latest_saved.update(await runtime.read(
                        self.interactive_pages.supplement_page_status, topic_id, latest_saved["run_id"]))
                return {"items": items}
            if latest_saved and not active:
                receipt = await topic_supplement_run(latest_saved["run_id"])
                latest_saved.update({key: value for key, value in receipt.items() if key != "content"})
                current = receipt.get("content", current)
            return {"items": items, "content": current}

        @app.get("/api/topic-supplement-runs/{run_id}")
        async def topic_supplement_run(run_id: str):
            from siada.services.proactive.interactive_pages import fingerprint

            try:
                run = self.production.run(run_id)
            except ProactiveError as exc:
                if exc.code != "not_found":
                    raise
                return {"run_id": run_id, "status": "interrupted",
                        "error_message": "更新任务已不可用，请核对当前主题后重试。"}
            target = run["input"]["task"].get("target_topic")
            if target is None:
                raise ProactiveError("not_found", "当前进程中没有该主题补充任务。", 404)
            receipt = {key: run.get(key) for key in ("run_id", "status", "error", "error_message")}
            if run["status"] == "succeeded":
                current = await runtime.read(self.topics.content, target["id"])
                topic = current["topic"]
                after = {"type": "topic", "id": topic["id"], "title": topic["name"],
                         "content": current["content"],
                         "sources": self.interactive_pages._sources(
                             sorted(topic["entries"], key=lambda entry: entry["id"]))}
                state = self.interactive_pages.state.get(f"topic:{topic['id']}", {})
                if current["content"] and state.get("handled_hash") != fingerprint(after):
                    if state.get("after") == after and state.get("error"):
                        receipt.update(status="page_failed", error_message="主题原文已更新，交互页更新失败。")
                    else:
                        receipt["status"] = "updating_page"
                receipt["content"] = current
            return receipt

        @app.post("/api/entries/{entry_id}/topic-link")
        @app.delete("/api/entries/{entry_id}/topic-link")
        async def topic_link(entry_id: int, body: TopicLink, request: Request):
            if (request.method == "DELETE") != (body.topic_id is None):
                raise ProactiveError("invalid_topic", "请选择主题；解除主题时主题 ID 必须为空。")
            await runtime.call(self.topics.link, entry_id, body)
            return await runtime.read(journal.detail, entry_id)

        @app.post("/api/production-runs/{run_id}/retry")
        async def retry_production(run_id: str):
            result = await self.production.retry(run_id)
            production_event("retry_queued", result, retry_source="manual", next_attempt=1)
            return result

        @app.get("/api/production-runs/{run_id}")
        async def production_run(run_id: str):
            return self.production.run(run_id)

        @app.get("/api/goals")
        async def goal_list(
            lifecycle: str | None = None, category: str | None = None,
            tag_id: int | None = Query(default=None, gt=0), search: str | None = None,
            limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
            sort: str = "updated", view: Literal["full", "cards"] = "full",
            collaboration: Literal["sent", "received"] | None = None,
            updated_from: date | None = None, updated_to: date | None = None,
        ):
            return await runtime.read(
                goals.listing, lifecycle=lifecycle, category=category, tag_id=tag_id,
                search=search, limit=limit, offset=offset, sort=sort, cards=view == "cards",
                collaboration=collaboration, updated_from=updated_from, updated_to=updated_to,
            )

        @app.post("/api/goals", status_code=201)
        async def create_goal(body: GoalCreate):
            return await runtime.call(goals.create, body)

        @app.get("/api/goals/{goal_id}")
        async def goal_detail(goal_id: int):
            return await runtime.read(goals.detail, goal_id)

        @app.get("/api/goals/{goal_id}/todos")
        async def goal_card_todos(
            goal_id: int, version: int = Query(gt=0),
            limit: int = Query(default=CARD_TODO_PAGE_SIZE, ge=1, le=50),
            offset: int = Query(default=CARD_TODO_PAGE_SIZE, ge=0),
            search: str | None = None,
            collaboration: Literal["sent", "received"] | None = None,
            updated_from: date | None = None, updated_to: date | None = None,
        ):
            return await runtime.read(
                goals.card_todos, goal_id, version=version, limit=limit, offset=offset, search=search,
                collaboration=collaboration, updated_from=updated_from, updated_to=updated_to,
            )

        @app.get("/api/goals/{goal_id}/evidence-options")
        async def goal_evidence_options(goal_id: int):
            return await runtime.read(goals.evidence_options, goal_id)

        @app.patch("/api/goals/{goal_id}")
        async def edit_goal(goal_id: int, body: GoalEdit):
            return await runtime.call(goals.edit, goal_id, body)

        @app.delete("/api/goals/{goal_id}")
        async def delete_goal(goal_id: int, body: DeleteObject):
            return await runtime.call(goals.delete, "goals", goal_id, body)

        @app.get("/api/progress/{progress_id}")
        async def progress_detail(progress_id: int):
            return await runtime.read(goals.progress, progress_id)

        @app.post("/api/goals/{goal_id}/progress", status_code=201)
        async def create_progress(goal_id: int, body: ProgressCreate):
            return await runtime.call(goals.create_progress, goal_id, body)

        @app.patch("/api/progress/{progress_id}")
        async def edit_progress(progress_id: int, body: ProgressEdit):
            return await runtime.call(goals.edit_progress, progress_id, body)

        @app.get("/api/collaborators/search")
        async def search_collaborators(keyword: str = Query(min_length=1, max_length=64),
                                       limit: int = Query(default=8, ge=1, le=20)):
            return await runtime.call(goals.search_collaborators, keyword, limit)

        @app.post("/api/progress/{progress_id}/collaboration")
        async def share_todo(progress_id: int, body: TodoCollaboration):
            return await runtime.call(goals.share_todo, progress_id, body)

        @app.delete("/api/progress/{progress_id}/collaboration")
        async def revoke_todo_share(progress_id: int, body: TodoCollaborationRecall):
            return await runtime.call(goals.revoke_todo_share, progress_id, body)

        @app.delete("/api/progress/{progress_id}")
        async def delete_progress(progress_id: int, body: DeleteObject):
            return await runtime.call(goals.delete, "goal_progress", progress_id, body)

        @app.post("/api/entries/{entry_id}/goal-link")
        async def link_goal(entry_id: int, body: GoalLink):
            if body.goal_id is None:
                raise ProactiveError("invalid_goal", "请选择目标。")
            return await runtime.call(goals.link, entry_id, body)

        @app.delete("/api/entries/{entry_id}/goal-link")
        async def unlink_goal(entry_id: int, body: GoalLink):
            if body.goal_id is not None:
                raise ProactiveError("invalid_goal", "解除目标时目标 ID 必须为空。")
            return await runtime.call(goals.link, entry_id, body)

        @app.post("/api/goals/{goal_id}/evidence", status_code=201)
        async def goal_evidence(goal_id: int, body: Evidence):
            return await runtime.call(goals.evidence, "goal", goal_id, body)

        @app.post("/api/progress/{progress_id}/evidence", status_code=201)
        async def progress_evidence(progress_id: int, body: Evidence):
            return await runtime.call(goals.evidence, "progress", progress_id, body)

        @app.get("/api/goals/{goal_id}/plans/{kind}")
        async def goal_plan(goal_id: int, kind: str):
            return await runtime.read(goals.plan, goal_id, kind)

        @app.put("/api/goals/{goal_id}/plans/{kind}")
        async def save_goal_plan(goal_id: int, kind: str, body: PlanEdit):
            return await runtime.call(goals.save_plan, goal_id, kind, body)

        @app.get("/api/entries")
        async def entries(
            limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
            tag: str | None = None, important: bool | None = None,
            start: str | None = None, end: str | None = None,
            time_field: str = "create_time", search: str | None = None,
            topic_id: int | None = None, summarized_only: bool = False, unlinked_only: bool = False,
        ):
            return await runtime.read(journal.listing, limit=limit, offset=offset, tag=tag,
                                      important=important, start=start, end=end,
                                      time_field=time_field, search=search, topic_id=topic_id,
                                      summarized_only=summarized_only, unlinked_only=unlinked_only)

        @app.get("/api/entries/calendar")
        async def calendar(month: str, time_field: str = "create_time"):
            return await runtime.read(journal.calendar, month, time_field=time_field)

        @app.get("/api/entries/generation-status")
        async def entry_generation_status(
            entry_id: list[int] | None = Query(default=None, max_length=100),
            pending_entry_id: list[int] | None = Query(default=None, max_length=100),
        ):
            ids = entry_id or []
            if any(not 0 < value <= SQLITE_MAX_ID for value in [*ids, *(pending_entry_id or [])]):
                raise ProactiveError("invalid_id", "随手记 ID 无效。")
            return await runtime.read(generation_statuses, runtime.storage, ids, pending_entry_ids=pending_entry_id)

        @app.post("/api/entries", status_code=201)
        async def create_entry(body: CreateNote):
            return await journal.create(body)

        @app.post(JOURNAL_IMAGE_CREATE_PATH, status_code=201)
        async def create_image_entry(request: Request):
            return await journal.create(await _image_submission(request))

        @app.get(RECORDING_IMAGE_ROUTE + "{session_id}/{image}")
        async def recording_image(session_id: str, image: str):
            path, mime = await runtime.read(runtime.storage.files.recording_image_path, f"{session_id}/{image}")
            return FileResponse(path, media_type=mime, headers={"Cross-Origin-Resource-Policy": "same-origin"})

        @app.get("/api/entries/{entry_id}/images/{image_id}")
        async def cloud_image(image_id: str, entry_id: int = PathParam(ge=1, le=SQLITE_MAX_ID)):
            content, mime = await runtime.read(journal.cloud_image, entry_id, image_id)
            return Response(content, media_type=mime, headers={
                "Cross-Origin-Resource-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
            })

        @app.post("/api/entries/quick", status_code=201)
        async def create_quick_note(body: QuickNote):
            receipt = await journal.create(CreateNote(
                requestId=body.requestId, content=body.content, saveMode="raw",
            ))
            return {"id": receipt["entry"]["id"]}

        @app.get("/api/entries/{entry_id}")
        async def entry_detail(entry_id: int):
            return await runtime.read(journal.detail, entry_id)

        @app.get("/api/entries/{entry_id}/attachment")
        async def entry_attachment(
            entry_id: int = PathParam(ge=1, le=SQLITE_MAX_ID), download: bool = False,
        ):
            item = await runtime.read(journal.note_attachment, entry_id)
            media_type = "application/octet-stream" if download else item["media_type"]
            disposition = "attachment" if media_type == "application/octet-stream" else "inline"
            return Response(item["data"], media_type=media_type, headers={
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(item['name'], safe='')}",
                "Cross-Origin-Resource-Policy": "same-origin",
            })

        @app.get("/api/entries/{entry_id}/references")
        async def entry_references(entry_id: int):
            return await runtime.read(journal.references, entry_id)

        @app.get("/api/entries/{entry_id}/recording")
        async def entry_recording(entry_id: int):
            return await runtime.read(journal.recording, entry_id)

        @app.get("/api/entries/{entry_id}/todos")
        async def entry_todos(entry_id: int):
            return await runtime.read(journal.linked_todos, entry_id)

        @app.post("/api/entries/{entry_id}/recording", status_code=201)
        async def organize_entries(entry_id: int, body: OrganizeNotes):
            return await journal.organize(entry_id, body)

        @app.patch("/api/entries/{entry_id}")
        async def edit_entry(entry_id: int, body: EditNote):
            result = await runtime.call(journal.edit, entry_id, body.model_dump(exclude_unset=True))
            if result["recording"] and result["recording"]["recordingRunId"]:
                runtime.notify(await runtime.read(runtime.storage.run, result["recording"]["recordingRunId"]))
            return result

        @app.post("/api/entries/{entry_id}/resave")
        async def resave_entry(entry_id: int, body: ResaveNote):
            return await journal.resave(entry_id, body.model_dump(exclude_unset=True))

        @app.put("/api/entries/{entry_id}/meaning")
        async def entry_meaning(entry_id: int, body: Meaning):
            await runtime.call(runtime.storage.update, "entries", entry_id, body.model_dump())
            return await runtime.read(journal.detail, entry_id)

        @app.delete("/api/entries/{entry_id}")
        async def delete_entry(entry_id: int):
            await runtime.call(runtime.storage.delete, "entries", entry_id)
            return {"deletedId": entry_id}

        @app.get("/api/recording-runs/{run_id}")
        async def recording_run(run_id: str):
            return await runtime.read(journal.snapshot, run_id)

        @app.post("/api/recording-runs/{run_id}/answers")
        async def answer(run_id: str, body: Answer):
            return await journal.command(run_id, body, "answer")

        @app.post("/api/recording-runs/{run_id}/finish", status_code=202)
        async def finish(run_id: str, body: RunCommand):
            return await journal.command(run_id, body, "finish")

        @app.post("/api/recording-runs/{run_id}/retry")
        async def retry(run_id: str, body: RunCommand):
            return await journal.command(run_id, body, "retry")

        @app.exception_handler(ProactiveError)
        async def business_error(request: Request, exc: ProactiveError):
            return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status)

        @app.exception_handler(RequestValidationError)
        async def validation_error(request: Request, exc: RequestValidationError):
            return JSONResponse({"code": "invalid_request", "message": "Invalid request fields or values."}, status_code=422)

        @app.exception_handler(sqlite3.Error)
        @app.exception_handler(OSError)
        async def storage_error(request: Request, exc: sqlite3.Error | OSError):
            logger.error("V3 storage request failed path=%s", request.url.path, exc_info=exc)
            return JSONResponse(
                {"code": "storage_unavailable", "message": "The business store could not complete this request."},
                status_code=503,
            )

        @app.get("/api/requests/{request_id}")
        async def request_result(request_id: str):
            return await runtime.read(runtime.storage.request, request_id)

        @app.get("/api/runs/{run_id}")
        async def run_status(run_id: str):
            return await runtime.read(runtime.storage.run, run_id)

        @app.post("/api/runs/{run_id}/cancel", status_code=202)
        async def cancel_run(run_id: str, body: CancelRequest):
            return await runtime.cancel(run_id)

        @app.post("/api/runs/{run_id}/responses")
        async def respond_to_run(run_id: str, body: RunResponse):
            return await runtime.respond(
                body.requestId, run_id, body.interactionId, body.inputSequence, body.answer,
            )

        @app.get("/api/events")
        async def events(
            request: Request, recordingRunId: str | None = Query(default=None),
            sessionId: str | None = Query(default=None),
        ):
            if (recordingRunId is None) == (sessionId is None):
                raise ProactiveError("invalid_subscription", "Specify exactly one recordingRunId or sessionId.")
            scope = identity(recordingRunId or sessionId)
            # Register before reading a snapshot so committed changes cannot fall into a gap.
            subscription = runtime.events.subscribe(scope)
            try:
                if recordingRunId:
                    raw = await runtime.read(runtime.storage.run, recordingRunId)
                    if raw["kind"] != "recording":
                        raise ProactiveError("invalid_subscription", "This run is not a recording run.")
                    snapshot = (await runtime.read(journal.snapshot, recordingRunId)
                                if "phase" in raw["input"] else raw)
                    event_type = "recording.snapshot"
                else:
                    # Conversation snapshots need the conversation service from 4.7.
                    raise ProactiveError("conversation_service_unavailable", "Conversation services are not connected.", 503)
            except BaseException:
                runtime.events.unsubscribe(scope, subscription)
                raise

            async def stream():
                def frame(event):
                    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                try:
                    yield frame({"type": event_type, "recordingRunId": scope, "run": snapshot})
                    yield frame({"type": "subscription.ready", "recordingRunId": scope})
                    while not await request.is_disconnected():
                        try:
                            event = await asyncio.wait_for(subscription.queue.get(), timeout=15)
                            yield frame(event)
                            if event["type"] in {"subscription.reset", "subscription.closed"}:
                                break
                        except TimeoutError:
                            yield ": keepalive\n\n"
                finally:
                    runtime.events.unsubscribe(scope, subscription)
            return StreamingResponse(stream(), media_type="text/event-stream")