"""Jev native Decisions API transport."""

import json
import logging
import time
from typing import Any

import httpx

from siada.provider.decision.base import (
    DecisionConfig, DecisionFailureReason, DecisionProvider, DecisionUnavailable,
)
from siada.provider.decision.logging import get_decision_log_id

logger = logging.getLogger(__name__)
JEV_ENDPOINT = "https://www.jevai.org/api/v1/decisions"
JEV_MAX_BODY_BYTES = 32 * 1024


class JevDecisionProvider(DecisionProvider):
    async def decide(
        self, state: Any, questions: dict[str, dict], config: DecisionConfig,
    ) -> dict:
        if not config.api_key or not config.api_key.strip():
            raise DecisionUnavailable(DecisionFailureReason.MISSING_CREDENTIALS)
        endpoint = httpx.URL(config.endpoint or JEV_ENDPOINT)
        if endpoint.scheme != "https" or endpoint.username or endpoint.password:
            raise DecisionUnavailable(DecisionFailureReason.INVALID_ENDPOINT)
        body = {"state": state, "questions": questions}
        if config.model is not None:
            body["model"] = config.model
        content = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(content) > JEV_MAX_BODY_BYTES:
            raise DecisionUnavailable(DecisionFailureReason.INPUT_TOO_LARGE)
        headers = {
            **{key: value for key, value in config.extra_headers.items()
               if key.lower() not in {"authorization", "content-type"}},
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=config.timeout, follow_redirects=False) as client:
            started = time.perf_counter()
            logger.info("[decision] request_started id=%s provider=jev", get_decision_log_id())
            response = await client.post(endpoint, headers=headers, content=content)
            logger.info("[decision] request_finished id=%s provider=jev http_status=%s elapsed_ms=%.1f",
                        get_decision_log_id(), response.status_code, (time.perf_counter() - started) * 1000)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0:
                raise DecisionUnavailable(DecisionFailureReason.UPSTREAM_ERROR)
            return payload["data"]["answers"]