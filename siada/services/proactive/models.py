"""Strict business contracts and the single vocabulary used by SQLite."""

import calendar
import json
import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SQLITE_MAX_ID = 2**63 - 1
TOPIC_HAN_THRESHOLD = 50
TOPIC_WORD_THRESHOLD = 30
HAN_CHARACTER = re.compile(
    r"[\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U0002ee5f\U0002f800-\U0002fa1f\U00030000-\U0003347f]"
)
WORD = re.compile(r"\w+(?:['’-]\w+)*")


def is_long_topic_note(content: str) -> bool:
    """Count Han characters separately from words in mixed-language notes."""
    other_text, han_count = HAN_CHARACTER.subn(" ", content)
    if han_count > TOPIC_HAN_THRESHOLD:
        return True
    return sum(any(c.isalpha() for c in word) for word in WORD.findall(other_text)) > TOPIC_WORD_THRESHOLD


VOCABULARY = {
    "record_type": ("raw", "organized"),
    "review_type": ("daily", "weekly", "monthly"),
    "lifecycle": ("pending", "active", "completed"),
    "progress_type": ("todo",),
    "status": ("todo", "done"),
    "application_type": ("topic", "review", "goal", "todo"),
    "relation_type": ("source", "evidence"),
    "run_status": (
        "queued", "running", "input_required", "cancel_requested",
        "succeeded", "failed", "cancelled", "interrupted",
    ),
}
APPLICATION_TABLES = {
    "topic": "topics", "review": "reviews", "goal": "goals",
    "todo": "goal_progress",
}
TERMINAL_STATUSES = {"succeeded", "failed", "cancelled", "interrupted"}
PositiveID = Annotated[int, Field(ge=1, le=SQLITE_MAX_ID)]
Title = Annotated[str, Field(min_length=1, max_length=160)]
Body = Annotated[str, Field(max_length=10000)]
CAPTURE_TEXT_LIMIT = 32_000
IMPORT_TEXT_LIMIT = 100_000
CAPTURE_IMAGE_LIMIT = 32
IMPORT_IMAGE_LIMIT = 32
IMAGE_BYTE_LIMIT = 16 * 1024**2
CAPTURE_IMAGE_BYTES = 64 * 1024**2
IMPORT_IMAGE_BYTES = 64 * 1024**2


class ProactiveError(Exception):
    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def review_record_time(occurred_time: str | None, create_time: str) -> str:
    """Use the recording time for review attribution when event time is unknown."""
    return occurred_time if occurred_time is not None else create_time


def check_time(value: str | None, *, date_only: bool = False) -> str | None:
    if value is None:
        return None
    pattern = r"\d{4}-\d{2}-\d{2}" if date_only else r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    fmt = "%Y-%m-%d" if date_only else "%Y-%m-%d %H:%M:%S"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Invalid date format")
    datetime.strptime(value, fmt)
    return value


def source_id(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value):
        raise ProactiveError("invalid_source_id", "Source IDs must be canonical positive integers.")
    result = int(value)
    if result > SQLITE_MAX_ID:
        raise ProactiveError("invalid_source_id", "Source ID exceeds SQLite's integer range.")
    return result


def identity(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ProactiveError("invalid_identity", "Invalid request, run or interaction identity.")
    return value


def encode(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ProactiveError("invalid_json", "The supplied value is not valid JSON.") from exc


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*")
    @classmethod
    def dates(cls, value, info):
        if info.field_name in VOCABULARY and value not in VOCABULARY[info.field_name]:
            raise ValueError("Unknown business enum value")
        if info.field_name == "title" and not value.strip():
            raise ValueError("Title cannot be blank")
        if info.field_name in {
            "create_time", "created_at", "updated_at", "occurred_time", "completed_at",
        }:
            return check_time(value)
        if info.field_name in {"start_date", "end_date", "scheduled_date"}:
            return check_time(value, date_only=True)
        return value


NOTE_ATTACHMENT_MAX_BYTES = 100 * 1024 * 1024


class NoteAttachment(StrictModel):
    kind: Literal["image", "audio", "file"]
    name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(min_length=1, max_length=100)
    data: bytes = Field(min_length=1, max_length=NOTE_ATTACHMENT_MAX_BYTES)


class Entry(StrictModel):
    record_type: str = Field(default="raw", json_schema_extra={"enum": VOCABULARY["record_type"]})
    content: Annotated[str, Field(min_length=1, max_length=IMPORT_TEXT_LIMIT)]
    tags: list[str] = Field(default_factory=list)
    images: list[str] = Field(default_factory=list, max_length=IMPORT_IMAGE_LIMIT)
    recording_session_path: str | None = None
    occurred_time: str | None = None
    important: bool = False
    important_meaning: Body = ""
    create_time: str = Field(default_factory=now)

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, tags):
        if any(not tag.strip() for tag in tags):
            raise ValueError("Tags must be nonempty strings")
        return list(dict.fromkeys(tag.strip() for tag in tags))

    @model_validator(mode="after")
    def session(self):
        if (self.record_type == "organized") != (self.recording_session_path is not None):
            raise ValueError("Only organized records require a recording snapshot")
        return self


class Topic(StrictModel):
    name: Title
    content_path: str | None = None
    has_interactive_page: bool = False
    interactive_page_url: str | None = None
    create_time: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Topic name cannot be blank")
        return value


class Review(StrictModel):
    review_type: str = Field(json_schema_extra={"enum": VOCABULARY["review_type"]})
    start_date: str
    end_date: str
    content: Annotated[str, Field(min_length=1)]
    source_review_ids: list[PositiveID] = Field(default_factory=list, max_length=31)
    has_interactive_page: bool = False
    interactive_page_url: str | None = None
    create_time: str = Field(default_factory=now)

    @model_validator(mode="after")
    def period(self):
        start = datetime.strptime(self.start_date, "%Y-%m-%d").date()
        end = datetime.strptime(self.end_date, "%Y-%m-%d").date()
        days = (end - start).days
        valid = (
            (self.review_type == "daily" and days == 0)
            or (self.review_type == "weekly" and start.weekday() == 0 and days == 6)
            or (self.review_type == "monthly" and start.day == 1 and start.year == end.year
                and start.month == end.month and end.day == calendar.monthrange(start.year, start.month)[1])
        )
        if not valid:
            raise ValueError("Review dates do not match its calendar period")
        if self.source_review_ids and (
            self.review_type == "daily" or len(set(self.source_review_ids)) != len(self.source_review_ids)
        ):
            raise ValueError("Only summaries can cite distinct lower-period reviews")
        return self


class Goal(StrictModel):
    title: Title
    category: Title | None = None
    content: Body = ""
    lifecycle: str = Field(default="pending", json_schema_extra={"enum": VOCABULARY["lifecycle"]})
    overview_plan_path: str | None = None
    detailed_plan_path: str | None = None
    row_version: Annotated[int, Field(ge=1)] = 1
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)


class Progress(StrictModel):
    progress_type: str = Field(json_schema_extra={"enum": VOCABULARY["progress_type"]})
    parent_id: PositiveID
    title: Title
    content: Body = ""
    status: str = Field(default="todo", json_schema_extra={"enum": VOCABULARY["status"]})
    scheduled_date: str | None = None
    estimated_hours: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    completed_at: str | None = None
    position: Annotated[int, Field(ge=0)] = 0
    row_version: Annotated[int, Field(ge=1)] = 1
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)

    @model_validator(mode="after")
    def completion(self):
        if (self.status == "done") != (self.completed_at is not None):
            raise ValueError("Completion time is required only for done progress")
        return self


class Relation(StrictModel):
    application_type: str = Field(json_schema_extra={"enum": VOCABULARY["application_type"]})
    application_id: PositiveID
    entry_id: PositiveID
    relation_type: str = Field(default="source", json_schema_extra={"enum": VOCABULARY["relation_type"]})
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)

    @model_validator(mode="after")
    def evidence(self):
        if self.relation_type == "evidence" and self.application_type in {"topic", "review"}:
            raise ValueError("Evidence is only supported for goals and progress")
        return self


MODELS = {
    "entries": Entry, "topics": Topic, "reviews": Review, "goals": Goal,
    "goal_progress": Progress, "application_entry_relations": Relation,
}