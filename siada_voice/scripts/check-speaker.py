"""Offline embedding check with disjoint sets of consented, single-utterance WAVs."""
import argparse
import hashlib
from pathlib import Path
import time
import wave

import numpy as np

from skydive_agent.audio.speaker import SherpaModel, Thresholds
from skydive_agent.audio.vad import SileroVAD


def voiced_audio(path: Path, vad: SileroVAD) -> bytes:
    with wave.open(str(path)) as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (16000, 1, 2):
            raise ValueError("Expected mono 16 kHz PCM16 WAV")
        vad.reset()
        events = vad.feed(source.readframes(source.getnframes()))
    if sum(event.kind == "speech_start" for event in events) != 1:
        raise ValueError("Expected one speech segment per file")
    return b"".join(e.pcm[-e.voiced_bytes:] for e in events if e.voiced_bytes)[:96000]


def evaluate(model: SherpaModel, directory: Path, names: list[str], count: int) -> None:
    vad = SileroVAD()
    vectors = {}
    elapsed = []
    for name in names:
        for index in range(count):
            pcm = voiced_audio(directory / f"{name}-{index}.wav", vad)
            if len(pcm) < 38400:
                raise ValueError("Expected at least 1.2 seconds of effective speech")
            start = time.monotonic()
            v = model.extract(pcm)
            elapsed.append((time.monotonic() - start) * 1000)
            if v is None:
                raise ValueError("Extractor produced no usable embedding")
            vectors[name, index] = v
    positive, negative = [], []
    for name in names:
        anchor = vectors[name, 0]
        for (speaker, index), vector in vectors.items():
            if index:
                (positive if speaker == name else negative).append(float(anchor @ vector))
    print("compute ms p50/p95", np.percentile(elapsed, [50, 95]))
    for label, scores in [("owner", positive), ("other", negative)]:
        print(label, len(scores), "min/p05/p50/p98/max", np.percentile(scores, [0, 5, 50, 98, 100]))
    print("false accepts", sum(s >= model.thresholds.accept for s in negative), "/", len(negative))
    print("false rejects", sum(s < model.thresholds.accept for s in positive), "/", len(positive))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("directory", type=Path)
    parser.add_argument("names", nargs="+", help="WAV prefixes, numbered from 0 for the anchor")
    parser.add_argument("--count", type=int, default=5)
    parser.add_argument("--accept", type=float, required=True)
    args = parser.parse_args()
    if len(set(args.names)) < 2 or args.count < 2:
        parser.error("Need multiple speakers and utterances")
    with args.model.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != args.sha256:
            parser.error("Unexpected model digest")
    evaluate(SherpaModel(args.model, args.sha256, Thresholds(-1, args.accept, 1)),
             args.directory, args.names, args.count)