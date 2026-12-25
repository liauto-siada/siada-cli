"""Session-owned admission queue. Only the head may contact a remote ASR or Intent."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import time
from typing import Callable

import numpy as np

from .. import voice_timing as timing
from ..config import SpeakerConfig
from .speaker import Extractor, on_worker, unit


@dataclass(eq=False)
class Candidate:
    key: tuple[str, int, int]
    epoch: int
    running: bool
    local: bool
    trace: timing.VoiceTrace = field(default_factory=timing.VoiceTrace)
    turn: asyncio.Event = field(default_factory=asyncio.Event)
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    pcm: bytearray = field(default_factory=bytearray)
    voiced: int = 0
    clipped: int = 0
    audio: bytes = b""
    partials: deque[str] = field(default_factory=lambda: deque(maxlen=3))
    partial: asyncio.Task | None = None
    early: asyncio.Task | None = None
    full: asyncio.Task | None = None
    full_size: int = 0
    conflicting_onset: bool = False
    task_serial: int = 0
    job: asyncio.Task | None = None
    deadline: asyncio.TimerHandle | None = None
    intent_id: int | None = None
    outcome: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def clear_audio(self) -> None:
        self.audio = b""
        self.pcm.clear()
        for task in (self.early, self.full, self.partial):
            if task:
                task.cancel()
        self.early = self.full = self.partial = None


class SpeakerGate:
    def __init__(self, session_id: str, cfg: SpeakerConfig, clock=time.monotonic,
                 notify: Callable[[str], None] = lambda reason: None):
        self.session_id, self.cfg, self.clock, self.notify = session_id, cfg, clock, notify
        self.generation = self.seq = self.failures = 0
        self.enabled = False
        self.model: Extractor | None = None
        self.anchor = None
        self.recent = deque(maxlen=4)
        self.last_trusted_at = 0.
        self.queue: list[Candidate] = []
        self.current: Candidate | None = None
        self.last_hint = float("-inf")

    @property
    def state(self) -> str:
        if not self.enabled:
            return "off"
        if self.model is None:
            return "unavailable"
        if self.anchor is None:
            return "empty"
        return "active" if self.recent else "provisional"

    def reset(self, enabled: bool, model: Extractor | None) -> None:
        self.generation += 1
        self.cancel()
        self.enabled, self.model = enabled, model if enabled else None
        self.anchor = None
        self.recent.clear()
        self.last_trusted_at = self.failures = 0

    def cancel(self) -> None:
        for c in list(self.queue):
            self.release(c)

    def expire(self, running: bool) -> None:
        age = self.clock() - self.last_trusted_at
        if ((self.state == "provisional" and age >= 60)
                or (self.state == "active" and not running and age >= self.cfg.idle_ttl_s)):
            self.reset(True, self.model)
            self.notify("expired")

    def score(self, vector: np.ndarray) -> float:
        centroid = unit(np.mean(self.recent, axis=0)) if self.recent else self.anchor
        return min(float(vector @ self.anchor), float(vector @ centroid)) if centroid is not None else -1.

    def classify(self, vector: np.ndarray | None) -> str:
        if not self.model:
            return "reject"
        if self.anchor is None:
            return "first"
        if vector is None:
            return "uncertain"
        score = self.score(vector)
        if score < self.model.thresholds.reject:
            return "reject"
        return "match" if score >= self.model.thresholds.accept else "uncertain"

    def learn(self, vector: np.ndarray | None, outcome: str) -> None:
        if self.model is None or vector is None:
            return
        if self.anchor is None:
            if outcome != "START_ACCEPTED":
                return
            self.anchor = vector.copy()
        elif (outcome in {"START_ACCEPTED", "APPEND_COMMITTED", "INTERRUPT_COMMITTED"}
              and self.score(vector) >= self.model.thresholds.update):
            self.recent.append(vector)
        else:
            return
        self.last_trusted_at = self.clock()
        timing.mark("speaker_profile_changed", state=self.state, generation=self.generation)
        self.notify("trusted")

    def hint(self, reason: str) -> None:
        if self.clock() - self.last_hint >= 3:
            self.last_hint = self.clock()
            self.notify(reason)

    def start(self, epoch: int, running: bool, local: bool) -> Candidate | None:
        self.expire(running)
        self.current = None
        if not self.model:
            return None
        self.seq += 1
        c = Candidate((self.session_id, self.generation, self.seq), epoch, running, local)
        with timing.bind(c.trace):
            if len(self.queue) >= 3:
                timing.mark("speaker_released", seq=self.seq, reason="overflow")
                self.hint("overflow")
                return None
            timing.mark("speaker_candidate", seq=self.seq, generation=self.generation)
            timing.mark("vad_start")
            c.deadline = asyncio.get_running_loop().call_later(30, self.timeout, c)
        if not self.queue:
            c.turn.set()
        self.queue.append(c)
        self.current = c
        return c

    def timeout(self, c: Candidate) -> None:
        if c in self.queue:
            self.release(c)
            self.hint("timeout")

    def release(self, c: Candidate) -> None:
        if c not in self.queue:
            return
        self.queue.remove(c)
        if self.current is c:
            self.current = None
        if c.deadline:
            c.deadline.cancel()
        if c.job and c.job is not asyncio.current_task():
            c.job.cancel()
        c.outcome.cancel()
        c.clear_audio()
        c.partials.clear()
        with timing.bind(c.trace):
            timing.mark("speaker_released", seq=c.key[2], voiced_ms=c.voiced / 32)
        if self.queue:
            self.queue[0].turn.set()

    async def _extract(self, pcm: bytes) -> np.ndarray | None:
        start = self.clock()
        try:
            vector = await on_worker(self.model.extract, pcm)
            return unit(vector) if vector is not None else None
        except Exception:
            timing.mark("speaker_error")
            return None
        finally:
            timing.mark("speaker_compute", elapsed_ms=(self.clock() - start) * 1000)

    def add(self, c: Candidate, voiced: bytes) -> None:
        c.voiced += len(voiced)
        samples = np.frombuffer(voiced, "<i2")
        c.clipped += int(np.count_nonzero((samples >= 32760) | (samples <= -32760)))
        c.pcm.extend(voiced[:96000 - len(c.pcm)])
        if not c.early and c.voiced >= self.cfg.min_verify_ms * 32:
            c.early = asyncio.create_task(self._extract(bytes(c.pcm)))
        if len(c.pcm) == 96000:
            self.prepare_full(c)

    def prepare_full(self, c: Candidate) -> None:
        # Use trailing silence to hide compute time. Never submit a third extraction.
        if c.early and not c.full and len(c.pcm) > self.cfg.min_verify_ms * 32:
            c.full_size = len(c.pcm)
            c.full = asyncio.create_task(self._extract(bytes(c.pcm)))

    async def _verify(self, c: Candidate) -> np.ndarray | None:
        if not c.early:
            return None
        self.prepare_full(c)
        early = await c.early
        if not c.full:
            return early
        full = await c.full
        # A conflicting onset is not a reliable enrollment sample.
        if early is not None and full is not None and float(early @ full) < self.model.thresholds.reject:
            c.conflicting_onset = True
        return full

    async def process(self, c: Candidate, transcribe, admit, valid, asr_timeout: float) -> None:
        """Run local recognition and verification concurrently, serialize business commits."""
        verify = local = None
        try:
            await c.ended.wait()
            verify = asyncio.create_task(self._verify(c))
            if c.local:
                local = asyncio.create_task(transcribe(c))
                async with asyncio.timeout(asr_timeout):
                    result = await local
            start = self.clock()
            try:
                async with asyncio.timeout(self.cfg.extra_wait_ms / 1000):
                    vector = await verify
            except TimeoutError:
                vector = None
            wait_ms = (self.clock() - start) * 1000
            c.pcm.clear()
            if c.local:
                c.audio = b""
            await c.turn.wait()
            if c not in self.queue or not valid(c):
                self.hint("epoch_changed")
                return
            if c.early:
                self.failures = self.failures + 1 if vector is None else 0
                if self.failures >= 3:
                    self.reset(True, None)
                    self.notify("inference_failed")
                    return
                if vector is None and self.anchor is None:
                    self.hint("recognition_failed")
                    return
            decision = self.classify(vector)
            timing.mark("speaker_decision", seq=c.key[2], reason=decision, wait_ms=wait_ms)
            if decision == "reject":
                return
            if not c.local:
                if decision == "uncertain":
                    self.hint("uncertain")
                    return
                async with asyncio.timeout(asr_timeout):
                    result = await transcribe(c)
            c.clear_audio()
            if c not in self.queue or not valid(c):
                self.hint("epoch_changed")
                return
            if await admit(c, result, decision):
                c.partials.clear()
                outcome = await c.outcome
                if (c in self.queue and not c.conflicting_onset
                        and (c.full_size or c.voiced) >= self.cfg.min_enroll_ms * 32
                        and c.clipped * 200 < c.voiced):
                    self.learn(vector, outcome)
        except TimeoutError:
            self.hint("timeout")
        except Exception:
            timing.mark("speaker_error")
            self.hint("recognition_failed")
        finally:
            for task in (verify, local):
                if task:
                    task.cancel()
            self.release(c)