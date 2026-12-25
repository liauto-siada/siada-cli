"""Shared decision configuration, provider interface and answer validation."""

import math
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class DecisionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    provider: str | None = Field(default=None, min_length=1)
    model: str | None = Field(default=None, min_length=1)
    endpoint: str | None = Field(default=None, min_length=1)
    api_key: str | None = Field(default=None, min_length=1)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(default=5, gt=0, le=5)


class DecisionFailureReason(str, Enum):
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    MISSING_CREDENTIALS = "missing_credentials"
    INPUT_TOO_LARGE = "input_too_large"
    INVALID_ENDPOINT = "invalid_endpoint"
    INVALID_MODEL = "invalid_model"
    UPSTREAM_ERROR = "upstream_error"
    UNKNOWN_PROVIDER = "unknown_provider"
    PROVIDER_NOT_INSTALLED = "provider_not_installed"


class DecisionUnavailable(Exception):
    """A decision route cannot provide a usable answer; reasons are safe to log."""

    def __init__(
        self, reason: DecisionFailureReason | str = DecisionFailureReason.PROVIDER_UNAVAILABLE,
    ) -> None:
        # Keep custom-provider exception messages compatible without logging them.
        self.reason = reason if isinstance(reason, DecisionFailureReason) else DecisionFailureReason.PROVIDER_UNAVAILABLE
        super().__init__(reason.value if isinstance(reason, DecisionFailureReason) else reason)


class DecisionProvider(ABC):
    uses_managed_defaults = False

    @abstractmethod
    async def decide(
        self, state: Any, questions: dict[str, dict], config: DecisionConfig,
    ) -> dict:
        """Return answers indexed by the caller's question IDs."""


def validate_answers(questions: dict[str, dict], answers: Any) -> dict:
    """Check requested answers; preserve unknown response metadata."""
    if not isinstance(answers, dict) or not questions:
        raise ValueError("Missing decision answers")
    for key, question in questions.items():
        answer = answers.get(key)
        kind = question["type"]
        if not isinstance(answer, dict) or answer.get("type", kind) != kind:
            raise ValueError("Invalid decision answer type")
        value = answer.get(kind)
        if kind == "choice":
            criteria = question.get("criteria")
            if not isinstance(criteria, dict) or not isinstance(value, str) or value not in criteria:
                raise ValueError("Invalid decision choice")
        elif kind in ("noul", "score"):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("Invalid decision number")
            criteria = question.get("criteria")
            maximum = 1 if kind == "noul" else (
                len(criteria) - 1 if isinstance(criteria, list) and len(criteria) >= 2 else -1
            )
            if not 0 <= value <= maximum:
                raise ValueError("Decision number outside range")
        else:
            raise ValueError("Unsupported decision question")
    return answers