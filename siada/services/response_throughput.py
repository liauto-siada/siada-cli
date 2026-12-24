"""Live decode throughput and first-output latency, separate from usage accounting."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Any

from siada.foundation.logging import logger


@dataclass(frozen=True)
class ResponseTimingSample:
    output_tokens: int
    request_seconds: float
    ttft_seconds: float | None

    @classmethod
    def from_observation(cls, output_tokens: int | None, request_seconds: float | None,
                         ttft_seconds: float | None) -> ResponseTimingSample | None:
        if (type(output_tokens) is not int or output_tokens <= 0
                or type(request_seconds) not in (int, float)
                or not math.isfinite(request_seconds) or request_seconds <= 0):
            return None
        if (type(ttft_seconds) not in (int, float) or not math.isfinite(ttft_seconds)
                or not 0 <= ttft_seconds <= request_seconds):
            ttft_seconds = None
        return cls(output_tokens, request_seconds, ttft_seconds)

    @property
    def decode_seconds(self) -> float:
        # Missing first output is not a measurement of the decode interval.
        return self.request_seconds - self.ttft_seconds if self.ttft_seconds is not None else 0.0


CommittedTiming = tuple[str, ResponseTimingSample]


def ttft_p90(samples: list[float]) -> float | None:
    """Use nearest-rank p90, without interpolation or a cross-session history."""
    if not samples:
        return None
    ordered = sorted(samples)
    return ordered[(9 * len(ordered) + 9) // 10 - 1]


def publish_throughput(session: Any, *, restored: bool = False) -> None:
    """Publish a committed snapshot; transport failure must not invalidate it."""
    try:
        io = getattr(session.siada_config, "io", None)
        if getattr(io, "acp_enabled", False) is True:
            sample = session.state.latest_response_timing
            seconds = sample.decode_seconds if sample is not None else 0.0
            rate = sample.output_tokens / seconds if sample is not None and seconds > 0 else None
            if rate is not None and not math.isfinite(rate):
                rate = None
            ttft_samples = session.state.ttft_samples
            io._send_lifecycle_event({
                "type": "token_speed", "scope": "response", "session_id": session.session_id,
                "restored": restored,
                "samples": int(rate is not None),
                "output_tokens": sample.output_tokens if rate is not None else 0,
                "decode_seconds": seconds if rate is not None else 0.0,
                "tokens_per_second": rate,
                "ttft_samples": len(ttft_samples), "ttft_p90_seconds": ttft_p90(ttft_samples),
            })
    except Exception as error:
        logger.warning("Failed to publish response throughput: %s", error)


class ThroughputRun:
    """Own one run's live measurements without storing anything on cached models."""

    def __init__(self, context: Any):
        self.context = context
        self.session = context.session
        self.session_id = self.session.session_id
        self.resume_event = copy.deepcopy(getattr(context, "resume_event", None))
        self.finished = False

    def is_current(self) -> bool:
        return (not self.finished and self.context.session is self.session
                and self.session.session_id == self.session_id
                and getattr(self.context, "bound_session_id", self.session_id) == self.session_id
                and getattr(self.session.state, "throughput_run", None) is self
                and getattr(self.context, "resume_event", None) == self.resume_event)

    def committed(self, timing: CommittedTiming | None) -> None:
        if timing is None or not self.is_current():
            return
        identity, sample = timing
        state = self.session.state
        if identity in state.timed_response_ids:
            return
        state.timed_response_ids.add(identity)
        state.latest_response_timing = sample
        if sample.ttft_seconds is not None:
            state.ttft_samples.append(sample.ttft_seconds)
        publish_throughput(self.session)

    def finish(self, _task: Any = None) -> None:
        """Reject late publications after the SDK task terminates."""
        self.finished = True


def begin_throughput_run(context: Any) -> ThroughputRun | None:
    if context is None or getattr(context, "session", None) is None or getattr(context, "is_subagent", False):
        return None
    run = ThroughputRun(context)
    context.throughput_run = run
    context.session.state.throughput_run = run
    return run