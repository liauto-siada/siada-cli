"""Opt-in real-time replay. Only use local, consented PCM fixtures with one clear instruction each."""
import asyncio
import os
from pathlib import Path
import time
import wave

import numpy as np
import pytest

from skydive_agent import voice_timing as timing
from skydive_agent.api.skydive_session import MEDIA_HEADER, resample_pcm16
from skydive_agent.audio.asr import LocalSenseVoiceASR
from skydive_agent.audio.speaker import load_model, on_worker
from skydive_agent.audio.vad import SileroVAD
from skydive_agent.config import load_config
from test_voice_intent import make_session, until


@pytest.mark.skipif(not os.getenv("SPEAKER_REPLAY_DIR"), reason="Requires local weights and fixture WAVs")
def test_paired_replay(tmp_path):
    async def run():
        cfg = load_config(Path(__file__).parents[1] / "config.toml")
        model = await on_worker(load_model, Path(cfg.speaker.model_manifest))
        asr = LocalSenseVoiceASR(cfg.asr, auto_download=False)
        await asr.prewarm()
        rows = []
        for path in sorted(Path(os.environ["SPEAKER_REPLAY_DIR"]).glob("*.wav")):
            with wave.open(str(path)) as source:
                assert source.getnchannels() == 1 and source.getsampwidth() == 2
                pcm = resample_pcm16(source.readframes(source.getnframes()), source.getframerate(), 24000)
            pcm += bytes(24000)
            pair = []
            for enabled in (False, True):
                session, fake = make_session(tmp_path, "action")
                rt = session.runtime
                rt.asr = asr
                rt.vad = SileroVAD(cfg.vad)
                session.live_on = True
                session.speaker.reset(enabled, model)
                rt.vad.candidate_only = enabled
                fake.release.set()
                async def response(messages):
                    yield 'click 1 2\ndone "ok"\n'

                fake.stream_fast_action = response
                execute = fake.execute
                latencies = []

                async def measure(cmd, frame):
                    trace = timing.current.get()
                    if trace and trace.end and cmd.verb == "click":
                        latencies.append(timing.elapsed(trace.end))
                    return await execute(cmd, frame)

                rt.executor.execute = measure
                start = time.monotonic()
                try:
                    for offset in range(0, len(pcm), 1536):
                        stamp = offset / 48000
                        await asyncio.sleep(max(0, start + stamp - time.monotonic()))
                        await session.handle_binary(MEDIA_HEADER.pack(2, stamp, offset) + pcm[offset:offset + 1536])
                    await asyncio.wait_for(until(lambda: not session.speaker.queue and not session._asr_tasks
                                                 and rt.is_idle), 5)
                    assert latencies
                    pair.append(latencies[0])
                    if enabled:
                        assert session.speaker.state == "provisional"
                finally:
                    await rt.aclose()
            rows.append(pair)
        assert rows
        delta = np.diff(rows, axis=1)
        print("VAD end to simulated action ms", np.round(rows, 1).tolist(),
              "paired delta p50/p95", np.percentile(delta, [50, 95]))

    asyncio.run(run())