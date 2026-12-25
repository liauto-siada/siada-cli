"""Live decode throughput and first-output latency, separate from usage accounting."""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Any

from siada.foundation.logging import logger


@dataclass(frozen=True)
class ResponseTimingSample:
    output_tokens: int
    # Duration of the attempt that produced this sample; a retry restarts it.
    request_seconds: float
    # First user-visible output, including nonempty reasoning and tool output.
    ttft_seconds: float | None
    # First output-bearing event, including a reasoning item start. This is the
    # decode origin; TTFT can arrive later because reasoning summaries stream late.
    generation_seconds: float | None = None

    @classmethod
    def from_observation(cls, output_tokens: int | None, request_seconds: float | None,
                         ttft_seconds: float | None,
                         generation_seconds: float | None = None) -> ResponseTimingSample | None:
        if (type(output_tokens) is not int or output_tokens <= 0
                or type(request_seconds) not in (int, float)
                or not math.isfinite(request_seconds) or request_seconds <= 0):
            return None
        if (type(ttft_seconds) not in (int, float) or not math.isfinite(ttft_seconds)
                or not 0 <= ttft_seconds <= request_seconds):
            ttft_seconds = None
        if (type(generation_seconds) not in (int, float) or not math.isfinite(generation_seconds)
                or not 0 <= generation_seconds <= request_seconds):
            generation_seconds = None
        return cls(output_tokens, request_seconds, ttft_seconds, generation_seconds)

    @property
    def decode_seconds(self) -> float:
        # Prefer the generation origin so reasoning tokens divide by the interval
        # in which they were generated. Older samples only carry TTFT.
        start = self.generation_seconds if self.generation_seconds is not None else self.ttft_seconds
        return self.request_seconds - start if start is not None else 0.0


CommittedTiming = tuple[str, ResponseTimingSample]


def ttft_p90(samples: list[float]) -> float | None:
    """Use nearest-rank p90, without interpolation or a cross-session history."""
    if not samples:
        return None
    ordered = sorted(samples)
    return ordered[(9 * len(ordered) + 9) // 10 - 1]


@dataclass(eq=False)
class ThroughputTurn:
    """Live totals shared only by runs that serve the same user turn."""

    samples: int = field(default=0, init=False)
    output_tokens: int = field(default=0, init=False)
    decode_seconds: float = field(default=0.0, init=False)
    _started: bool = field(default=False, init=False, repr=False)

    def add(self, sample: ResponseTimingSample) -> None:
        seconds = sample.decode_seconds
        if seconds <= 0:
            return
        self.samples += 1
        self.output_tokens += sample.output_tokens
        self.decode_seconds += seconds


def publish_throughput(session: Any, *, restored: bool = False) -> None:
    """Publish a committed snapshot; transport failure must not invalidate it."""
    try:
        io = getattr(session.siada_config, "io", None)
        if getattr(io, "acp_enabled", False) is True:
            turn = session.state.throughput_turn
            rate = turn.output_tokens / turn.decode_seconds if turn is not None and turn.samples else None
            if rate is not None and (not math.isfinite(rate) or rate <= 0):
                rate = None
            ttft_samples = session.state.ttft_samples
            io._send_lifecycle_event({
                "type": "token_speed", "scope": "turn", "session_id": session.session_id,
                "restored": restored,
                "samples": turn.samples if rate is not None else 0,
                "output_tokens": turn.output_tokens if rate is not None else 0,
                "decode_seconds": turn.decode_seconds if rate is not None else 0.0,
                "tokens_per_second": rate,
                "ttft_samples": len(ttft_samples), "ttft_p90_seconds": ttft_p90(ttft_samples),
            })
    except Exception as error:
        logger.warning("Failed to publish turn throughput: %s", error)


class ThroughputRun:
    """Guard measurements from one SDK run without touching cached models."""

    def __init__(self, context: Any, turn: ThroughputTurn):
        self.context = context
        self.session = context.session
        self.session_id = self.session.session_id
        self.resume_event = copy.deepcopy(getattr(context, "resume_event", None))
        self.turn = turn
        self.finished = False

    def is_current(self) -> bool:
        return (not self.finished and self.context.session is self.session
                and self.session.session_id == self.session_id
                and getattr(self.context, "bound_session_id", self.session_id) == self.session_id
                and self.session.state.throughput_run is self
                and self.session.state.throughput_turn is self.turn
                and getattr(self.context, "resume_event", None) == self.resume_event)

    def committed(self, timing: CommittedTiming | None) -> None:
        if timing is None or not self.is_current():
            return
        identity, sample = timing
        state = self.session.state
        if identity in state.timed_response_ids:
            return
        state.timed_response_ids.add(identity)
        self.turn.add(sample)
        if sample.ttft_seconds is not None:
            state.ttft_samples.append(sample.ttft_seconds)
        publish_throughput(self.session)

    def finish(self, _task: Any = None) -> None:
        """Reject late publications after the SDK task terminates."""
        self.finished = True


def begin_throughput_run(context: Any, turn: ThroughputTurn | None = None) -> ThroughputRun | None:
    if context is None or getattr(context, "session", None) is None or getattr(context, "is_subagent", False):
        return None
    session = context.session
    if getattr(context, "bound_session_id", session.session_id) != session.session_id:
        return None
    if turn is None:
        turn = ThroughputTurn()
    state = session.state
    previous = state.throughput_turn
    if turn is not previous:
        if turn._started:
            # A continuation must not revive a turn replaced by another prompt or resume.
            return None
        turn._started = True
        state.throughput_turn = turn
    run = ThroughputRun(context, turn)
    context.throughput_run = run
    state.throughput_run = run
    if previous is not None and previous is not turn and previous.samples:
        publish_throughput(session)
    return run
