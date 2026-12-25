"""Provider-independent decision admission and general-model fallback."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from siada.config.conf_store import get_conf_section
from siada.provider.decision.base import DecisionConfig, DecisionUnavailable, validate_answers
from siada.provider.decision.factory import get_decision_provider
from siada.provider.decision.logging import decision_log_scope

logger = logging.getLogger(__name__)


async def decision_completion(
    state: Any,
    questions: dict[str, dict],
    *,
    fallback: Callable[[], Awaitable[dict]] | None = None,
) -> dict | None:
    """Try one configured provider, then one caller-supplied general model.

    Providers are stateless and calls retain no credentials or response state.
    Cancellation propagates. General-model failures belong to the caller and
    are never retried or hidden here.
    """
    with decision_log_scope() as decision_id:
        started = time.perf_counter()
        logger.info("[decision] started id=%s", decision_id)
        provider_name, stage, reason = "unselected", "config", "disabled"
        try:
            try:
                config = DecisionConfig.model_validate(get_conf_section("decision_model_config"))
                if config.enabled:
                    stage = "selection"
                    provider = get_decision_provider(config.provider)
                    provider_name = type(provider).__name__
                    if provider.uses_managed_defaults:
                        config = DecisionConfig(provider=config.provider)
                    async with asyncio.timeout(config.timeout):
                        logger.info("[decision] provider_selected id=%s provider=%s timeout_s=%s",
                                    decision_id, provider_name, config.timeout)
                        stage = "request"
                        answers = await provider.decide(state, questions, config)
                        stage = "validation"
                        result = validate_answers(questions, answers)
                        logger.info("[decision] completed id=%s source=dedicated provider=%s elapsed_ms=%.1f",
                                    decision_id, provider_name, (time.perf_counter() - started) * 1000)
                        return result
            except Exception as exc:
                if isinstance(exc, DecisionUnavailable):
                    reason = exc.reason.value
                elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                    reason = "timeout"
                elif isinstance(exc, httpx.HTTPStatusError):
                    reason = "http_error"
                elif isinstance(exc, httpx.TransportError):
                    reason = "transport_error"
                else:
                    reason = {"config": "invalid_config", "selection": "provider_unavailable",
                              "request": "provider_error", "validation": "invalid_response"}[stage]
                # Never log exception text, request input, credentials or endpoint URLs.
                logger.warning("[decision] provider_failed id=%s provider=%s reason=%s error_type=%s elapsed_ms=%.1f",
                               decision_id, provider_name, reason, type(exc).__name__,
                               (time.perf_counter() - started) * 1000)
            if fallback is None:
                logger.info("[decision] unavailable id=%s reason=%s elapsed_ms=%.1f",
                            decision_id, reason, (time.perf_counter() - started) * 1000)
                return None
            logger.info("[decision] fallback_started id=%s reason=%s", decision_id, reason)
            fallback_started = time.perf_counter()
            try:
                result = validate_answers(questions, await fallback())
            except Exception as exc:
                logger.warning("[decision] fallback_failed id=%s error_type=%s elapsed_ms=%.1f",
                               decision_id, type(exc).__name__, (time.perf_counter() - started) * 1000)
                raise
            logger.info("[decision] completed id=%s source=general fallback_elapsed_ms=%.1f elapsed_ms=%.1f",
                        decision_id, (time.perf_counter() - fallback_started) * 1000,
                        (time.perf_counter() - started) * 1000)
            return result
        except asyncio.CancelledError:
            logger.info("[decision] cancelled id=%s provider=%s elapsed_ms=%.1f",
                        decision_id, provider_name, (time.perf_counter() - started) * 1000)
            raise