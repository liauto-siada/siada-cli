"""Local speaker embeddings. All native operations use one dedicated worker."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Protocol

import numpy as np


_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-speaker")


async def on_worker(fn, arg):
    return await asyncio.get_running_loop().run_in_executor(_worker, fn, arg)


def unit(values) -> np.ndarray | None:
    v = np.asarray(values, dtype=np.float32)
    norm = np.linalg.norm(v)
    if v.ndim != 1 or not np.isfinite(norm) or norm < 1e-6:
        return None
    return v / norm


@dataclass(frozen=True)
class Thresholds:
    reject: float
    accept: float
    update: float

    def __post_init__(self):
        if (any(type(v) not in (int, float) for v in (self.reject, self.accept, self.update))
                or not -1 <= self.reject < self.accept < self.update <= 1):
            raise ValueError("Invalid speaker thresholds")


class Extractor(Protocol):
    thresholds: Thresholds
    model_id: str

    def extract(self, pcm: bytes) -> np.ndarray | None: ...


class SherpaModel:
    def __init__(self, path: Path, model_id: str, thresholds: Thresholds):
        import sherpa_onnx as sherpa

        self.model_id = model_id
        self.thresholds = thresholds
        config = sherpa.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=1)
        if not config.validate():
            raise ValueError("Invalid speaker model")
        self.backend = sherpa.SpeakerEmbeddingExtractor(config)
        if self.backend.dim <= 0 or not all(callable(getattr(self.backend, name, None))
                                           for name in ("create_stream", "is_ready", "compute")):
            raise ValueError("Unsupported speaker extractor")

    def extract(self, pcm: bytes) -> np.ndarray | None:
        stream = self.backend.create_stream()
        stream.accept_waveform(16000, np.frombuffer(pcm, "<i2").astype(np.float32) / 32768)
        stream.input_finished()
        if not self.backend.is_ready(stream):
            return None
        vector = unit(self.backend.compute(stream))
        return vector if vector is not None and vector.shape == (self.backend.dim,) else None


def load_model(manifest: Path) -> SherpaModel:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    path = (manifest.parent / data["model"]).resolve()
    if (path.parent != manifest.parent.resolve() or path.suffix != ".onnx"
            or data["sample_rate"] != 16000 or not data["version"] or data["calibrated"] is not True):
        raise ValueError("Missing calibrated speaker manifest")
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != data["sha256"]:
        raise ValueError("Speaker model hash mismatch")
    thresholds = Thresholds(data["reject"], data["accept"], data["update"])
    return SherpaModel(path, f'{data["version"]}:{digest}', thresholds)