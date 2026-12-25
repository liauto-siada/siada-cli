"""7x24 streaming VAD: Silero ONNX neural VAD (no PyTorch needed) + EnergyVAD fallback."""
from __future__ import annotations

import array
import importlib.util
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Protocol, runtime_checkable

from ..config import VADConfig, _default_user_data_dir


def rms_dbfs(pcm16: bytes) -> float:
    if len(pcm16) < 2:
        return -120.0
    samples = array.array("h")
    samples.frombytes(pcm16[: len(pcm16) - (len(pcm16) % 2)])
    if not samples:
        return -120.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    if mean_sq <= 0:
        return -120.0
    return 20.0 * math.log10(math.sqrt(mean_sq) / 32768.0)


@dataclass(frozen=True)
class VADEvent:
    kind: Literal["speech_start", "speech_chunk", "speech_partial", "speech_end", "speech_limit"]
    pcm: bytes
    duration_ms: float
    speech_prob: float | None = None
    trailing_silence_ms: float = 0.0
    voiced_bytes: int = 0


@runtime_checkable
class StreamingVAD(Protocol):
    backend_name: str

    @property
    def in_speech(self) -> bool: ...
    def reset(self) -> None: ...
    def feed(self, pcm16: bytes, *, interrupting: bool = False) -> list[VADEvent]: ...
    def flush(self) -> list[VADEvent]: ...


class _SpeechOnset:
    """Require sustained foreground speech before interrupting an active task."""

    def __init__(self, cfg: VADConfig) -> None:
        self.cfg = cfg
        self._start_bytes = 2 * math.ceil(cfg.sample_rate * cfg.start_ms / 1000)
        self._pre_roll = bytearray()
        self._voiced_bytes = 0
        self._interrupting = False

    def reset(self) -> None:
        self._pre_roll.clear()
        self._voiced_bytes = 0

    def feed(self, chunk: bytes, voiced: bool, dbfs: float, interrupting: bool) -> bytes | None:
        if not voiced or interrupting != self._interrupting:
            self.reset()
            self._interrupting = interrupting
        if not voiced:
            return None

        self._pre_roll.extend(chunk)
        if interrupting and dbfs < self.cfg.interrupt_dbfs:
            # Keep a bounded soft lead-in for ASR without counting it toward the start.
            self._voiced_bytes = 0
            if len(self._pre_roll) > self._start_bytes:
                del self._pre_roll[:len(self._pre_roll) - self._start_bytes]
            return None

        self._voiced_bytes += len(chunk)
        if self._voiced_bytes < self._start_bytes:
            return None
        initial = bytes(self._pre_roll)
        self.initial_voiced = self._voiced_bytes
        self.reset()
        return initial


class EnergyVAD:
    backend_name = "energy"

    def __init__(self, cfg: VADConfig | None = None):
        self.cfg = cfg or VADConfig()
        self._bytes_per_ms = self.cfg.sample_rate * 2 / 1000.0
        self._in_speech = False
        self._onset = _SpeechOnset(self.cfg)
        self._silence_ms = 0.0
        self._utterance = bytearray()
        self._last_partial_ms = 0.0

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def reset(self) -> None:
        self._in_speech = False
        self._onset.reset()
        self._silence_ms = 0.0
        self._utterance.clear()
        self._last_partial_ms = 0.0

    def feed(self, pcm16: bytes, *, interrupting: bool = False) -> list[VADEvent]:
        if len(pcm16) < 2:
            return []
        chunk = pcm16[: len(pcm16) - (len(pcm16) % 2)]
        dur_ms = len(chunk) / self._bytes_per_ms
        dbfs = rms_dbfs(chunk)
        voiced = dbfs >= self.cfg.speech_dbfs
        events: list[VADEvent] = []

        if not self._in_speech:
            initial = self._onset.feed(chunk, voiced, dbfs, interrupting)
            if initial is not None:
                self._in_speech = True
                self._silence_ms = 0.0
                self._last_partial_ms = 0.0
                self._utterance = bytearray(initial)
                events.append(VADEvent("speech_start", initial, len(initial) / self._bytes_per_ms))
            return events

        self._utterance.extend(chunk)
        total_ms = len(self._utterance) / self._bytes_per_ms
        if voiced:
            self._silence_ms = 0.0
            events.append(VADEvent("speech_chunk", chunk, dur_ms))
            if (
                self.cfg.streaming_partial
                and total_ms >= self.cfg.partial_min_ms
                and (total_ms - self._last_partial_ms) >= self.cfg.partial_interval_ms
            ):
                self._last_partial_ms = total_ms
                events.append(VADEvent("speech_partial", bytes(self._utterance), total_ms))
        else:
            self._silence_ms += dur_ms
            if self._silence_ms >= self.cfg.hangover_ms:
                full = bytes(self._utterance)
                events.append(VADEvent("speech_end", full, total_ms, trailing_silence_ms=self._silence_ms))
                self.reset()
            else:
                events.append(VADEvent("speech_chunk", chunk, dur_ms))
        return events

    def flush(self) -> list[VADEvent]:
        if not self._in_speech or not self._utterance:
            self.reset()
            return []
        full = bytes(self._utterance)
        total_ms = len(full) / self._bytes_per_ms
        self.reset()
        return [VADEvent("speech_end", full, total_ms)]


def _locate_silero_onnx(explicit_path: str = "") -> Path:
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.is_file():
            return p
        raise FileNotFoundError(f"Silero VAD ONNX not found: {p}")
    # Check bundled `models/silero_vad.onnx` inside standalone `.app` / user data dir / package tree first
    here = Path(__file__).resolve()
    extra_roots: list[Path] = []
    try:
        extra_roots.append(Path.cwd())
    except OSError:
        pass
    extra_roots.append(_default_user_data_dir())
    for root in [*extra_roots, *here.parents]:
        bundled = root / "models" / "silero_vad.onnx"
        if bundled.is_file():
            return bundled
    spec = importlib.util.find_spec("silero_vad")
    if spec is None or not spec.submodule_search_locations:
        raise FileNotFoundError("silero_vad not installed; run `pip install --no-deps silero-vad`")
    pkg_dir = Path(spec.submodule_search_locations[0]).resolve()
    for candidate in (pkg_dir / "data" / "silero_vad.onnx", pkg_dir / "files" / "silero_vad.onnx"):
        if candidate.is_file():
            return candidate
    matches = list(pkg_dir.rglob("silero_vad*.onnx"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"silero_vad.onnx not found in {pkg_dir}")


class _SileroOnnxScorer:
    def __init__(self, model_path: Path, sample_rate: int = 16000):
        import numpy as np
        import onnxruntime as ort

        self._np = np
        self.sample_rate = sample_rate
        self.context_samples = 64 if sample_rate == 16000 else 32
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self._sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"], sess_options=opts)
        self._input_names = [i.name for i in self._sess.get_inputs()]
        self.reset_states()

    def reset_states(self) -> None:
        np = self._np
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, self.context_samples), dtype=np.float32)

    def score(self, pcm16_window: bytes) -> float:
        np = self._np
        wav = np.frombuffer(pcm16_window, dtype=np.int16).astype(np.float32) / 32768.0
        x = wav.reshape(1, -1)
        if "state" in self._input_names:
            inp = np.concatenate([self._context, x], axis=1)
            out, self._state = self._sess.run(
                None,
                {"input": inp, "state": self._state, "sr": np.array(self.sample_rate, dtype=np.int64)},
            )
            self._context = inp[:, -self.context_samples :]
            return float(out[0][0])
        out, h, c = self._sess.run(
            None,
            {"input": x, "sr": np.array(self.sample_rate, dtype=np.int64), "h": self._state[0:1], "c": self._state[1:2]},
        )
        self._state = np.concatenate([h, c], axis=0)
        return float(out[0][0])


class SileroVAD:
    backend_name = "silero"
    candidate_only = False
    _discard = False

    def discard_segment(self) -> None:
        active = self._in_speech or bool(self._onset._pre_roll) or self._discard
        self.reset()
        self._discard = active

    def __init__(self, cfg: VADConfig | None = None, *, prob_fn: Callable[[bytes], float] | None = None):
        self.cfg = cfg or VADConfig()
        if self.cfg.sample_rate not in (8000, 16000):
            raise ValueError(f"SileroVAD requires 8000 or 16000 Hz, got {self.cfg.sample_rate}")
        self._window_bytes = (512 if self.cfg.sample_rate == 16000 else 256) * 2
        self._bytes_per_ms = self.cfg.sample_rate * 2 / 1000.0
        self._window_ms = self._window_bytes / self._bytes_per_ms
        self._scorer: _SileroOnnxScorer | None = None
        if prob_fn is not None:
            self._prob_fn = prob_fn
        else:
            self._scorer = _SileroOnnxScorer(_locate_silero_onnx(self.cfg.silero_model_path), self.cfg.sample_rate)
            self._prob_fn = self._scorer.score
        self._pending = bytearray()
        self._in_speech = False
        self._onset = _SpeechOnset(self.cfg)
        self._silence_ms = 0.0
        self._utterance = bytearray()
        self._last_partial_ms = 0.0

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def reset(self) -> None:
        self._pending.clear()
        self._discard = False
        self._in_speech = False
        self._onset.reset()
        self._silence_ms = 0.0
        self._utterance.clear()
        self._last_partial_ms = 0.0
        if self._scorer is not None:
            self._scorer.reset_states()

    def feed(self, pcm16: bytes, *, interrupting: bool = False) -> list[VADEvent]:
        if len(pcm16) < 2:
            return []
        self._pending.extend(pcm16[: len(pcm16) - (len(pcm16) % 2)])
        events: list[VADEvent] = []
        while len(self._pending) >= self._window_bytes:
            win = bytes(self._pending[: self._window_bytes])
            del self._pending[: self._window_bytes]
            prob = self._prob_fn(win)
            dbfs = rms_dbfs(win)
            voiced = dbfs >= self.cfg.speech_dbfs and prob >= self.cfg.silero_threshold
            if self._discard:
                self._silence_ms = 0 if voiced else self._silence_ms + self._window_ms
                if self._silence_ms >= self.cfg.hangover_ms:
                    self._discard = False
                    self._silence_ms = 0
                continue
            if not self._in_speech:
                initial = self._onset.feed(win, voiced, dbfs, interrupting)
                if initial is not None:
                    self._in_speech = True
                    self._silence_ms = 0.0
                    self._last_partial_ms = 0.0
                    self._utterance = bytearray(initial)
                    events.append(VADEvent("speech_start", initial, len(initial) / self._bytes_per_ms,
                                           prob, voiced_bytes=self._onset.initial_voiced))
                continue
            self._utterance.extend(win)
            total_ms = len(self._utterance) / self._bytes_per_ms
            if self.candidate_only and total_ms >= 30000:
                events.append(VADEvent("speech_limit", b"", total_ms))
                self._utterance.clear()
                self._in_speech = False
                self._discard = True
                continue
            if voiced:
                self._silence_ms = 0.0
                events.append(VADEvent("speech_chunk", win, self._window_ms, prob, voiced_bytes=len(win)))
                if (
                    self.cfg.streaming_partial
                    and total_ms >= self.cfg.partial_min_ms
                    and (total_ms - self._last_partial_ms) >= self.cfg.partial_interval_ms
                ):
                    self._last_partial_ms = total_ms
                    events.append(VADEvent("speech_partial", bytes(self._utterance), total_ms, prob))
            else:
                self._silence_ms += self._window_ms
                if self._silence_ms >= self.cfg.hangover_ms:
                    full = bytes(self._utterance)
                    events.append(VADEvent("speech_end", full, total_ms, prob, self._silence_ms))
                    self._in_speech = False
                    self._silence_ms = 0.0
                    self._last_partial_ms = 0.0
                    self._utterance.clear()
                    if self._scorer is not None:
                        self._scorer.reset_states()
                else:
                    events.append(VADEvent("speech_chunk", win, self._window_ms, prob, self._silence_ms))
        return events

    def flush(self) -> list[VADEvent]:
        if not self._in_speech or not self._utterance:
            self.reset()
            return []
        if self._pending:
            self._utterance.extend(self._pending)
        full = bytes(self._utterance)
        total_ms = len(full) / self._bytes_per_ms
        self.reset()
        return [VADEvent("speech_end", full, total_ms)]


def make_vad(cfg: VADConfig | None = None) -> StreamingVAD:
    c = cfg or VADConfig()
    b = c.backend.strip().lower()
    if b == "energy":
        return EnergyVAD(c)
    if b == "silero":
        return SileroVAD(c)
    if b == "auto":
        try:
            return SileroVAD(c)
        except Exception:
            return EnergyVAD(c)
    raise ValueError(f"unknown VAD backend: {c.backend!r}")
