"""Run from either checkout with VOICE_INTENT=0 or 1 and pytest -s."""
import asyncio
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import random
import subprocess
import time
from unittest.mock import AsyncMock

import httpx
import pytest
import skydive_agent
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import SkydiveAppSession
from skydive_agent.config import AppConfig
from skydive_agent.llm.client import LLMCallResult, UnifiedDualModeLLM
from skydive_agent.llm.siada_bridge import SiadaProviderBridge
from skydive_agent.types import ActionResult


CASES = {
    "N01": ("", ["北京"]),
    "N02": ("我下楼取快递了", ["北京"]),
    "A01": ("上海也查一下", ["北京", "上海"]),
    "I01": ("算了，改开日历", ["Calendar"]),
}
ENABLED = os.getenv("VOICE_INTENT") == "1"
SEED = 4205
SHA = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


class Desktop:
    last_usage = {}
    last_ttft_ms = None

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.actions = []
        self.results = []
        self.requests = 0
        self.focus = "weather"
        self.intent_calls = 0

    async def execute(self, command, frame):
        text = command.args.get("text")
        self.actions.append((command.verb, text, time.monotonic_ns()))
        if command.verb == "open_app":
            self.focus = text
            self.results.append(text)
        elif command.verb == "type":
            self.query = text
        elif command.verb == "press" and self.focus == "weather":
            self.results.append(self.query)
        return ActionResult(command=command, ok=True)

    async def stream_fast_action(self, messages):
        self.requests += 1
        prompt = str(messages[-1]["content"])
        if "[MODE: INTENT]" in prompt:
            self.intent_calls += 1
            if "日历" in prompt:
                for part in ("INT", "ERRU", "PT\nopen_", 'app "Calendar"\n'):
                    yield part
            elif "上海" in prompt:
                yield "APPEND\n查询上海天气"
            else:
                yield "IGNORE"
            return
        if self.requests == 1:
            self.started.set()
            await self.release.wait()
        if "日历" in prompt and self.focus != "Calendar":
            yield 'open_app "Calendar"\n'
        else:
            for city in ("北京", "上海"):
                if city in prompt and city not in self.results:
                    yield f'type "{city}"\npress enter\n'
                    break
        yield 'done "ok"\n'

    async def reflect_low_thinking(self, messages):
        self.requests += 1
        return LLMCallResult(content=json.dumps(dict(
            task_completed=True, should_continue=False, next_action_plan="",
            reason="verified", confidence=1.0,
        )), reasoning_content="", elapsed_ms=1, usage={})


    async def respond(self, request):
        if request.method != "POST":
            return httpx.Response(404)
        payload = json.loads(request.content)
        messages = payload["messages"]
        if not payload.get("stream"):
            answer = await self.reflect_low_thinking(messages)
            return httpx.Response(200, json={"choices": [{"message": {"content": answer.content}}]})
        events = [
            "data: " + json.dumps({"choices": [{"delta": {"content": part}}]})
            async for part in self.stream_fast_action(messages)
        ]
        return httpx.Response(200, text="\n\n".join(events + ["data: [DONE]\n"]))


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("source", ["siada", "custom"])
def test_replay(case, source, tmp_path, monkeypatch):
    asyncio.run(replay(case, source, tmp_path, monkeypatch))


async def replay(case, source, tmp_path, monkeypatch):
    text, expected = CASES[case]
    rng = random.Random(SEED)
    for repeat in range(int(os.getenv("REPEATS", "1"))):
        cfg = AppConfig()
        cfg.vad.backend = "energy"
        cfg.llm.source = source
        cfg.llm.api_key_cleared = True
        cfg.llm.model = "offline"
        cfg.llm.base_url = "https://example.invalid/v1"
        cfg.asr.mode = "mock"
        cfg.context.runs_dir = tmp_path / str(repeat)
        cfg.context.persistent_desktop_memory = False
        cfg.agent.allow_slow_bash = False
        if ENABLED:
            assert hasattr(cfg.agent, "intent_enabled")
            cfg.agent.intent_enabled = True
        desktop = Desktop()

        async def request(bridge, payload):
            async with bridge._lock:
                if payload["thinking"]:
                    yield (await desktop.reflect_low_thinking(payload["messages"])).content
                else:
                    async for chunk in desktop.stream_fast_action(payload["messages"]):
                        yield chunk

        monkeypatch.setattr(SiadaProviderBridge, "request", request)
        pool = httpx.AsyncClient(transport=httpx.MockTransport(desktop.respond))
        model = UnifiedDualModeLLM(cfg.llm, http_client=pool)
        base = SkyDiveRuntime(cfg, llm=model)
        session = SkydiveAppSession(AsyncMock(), base)
        rt = session.runtime
        rt.executor = desktop
        rt._frame_provider = None
        rt._fresh_frame_provider = None
        rt._capture_if_enabled = lambda *args: None
        rt._capture_post_action_frame = AsyncMock(return_value=(None, False))
        session._frame_ready.set()
        start = time.monotonic_ns()
        try:
            async with asyncio.timeout(5):
                await session._handle_final_transcript("查北京天气", 0)
                await desktop.started.wait()
                final = time.monotonic_ns()
                if text:
                    await session._handle_final_transcript(text, 0)
                for _ in range(rng.randrange(5)):
                    await asyncio.sleep(0)
                desktop.release.set()
                while not rt.is_idle:
                    await asyncio.sleep(0)
                print("REPLAY", json.dumps(dict(
                    sha=SHA, src=skydive_agent.__file__, python=platform.python_version(),
                    deps={k: importlib.metadata.version(k) for k in ("httpx", "pytest", "pydantic")},
                    seed=SEED, digest=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    enabled=ENABLED, case=case, repeat=repeat, start=start, final=final,
                    end=time.monotonic_ns(), actions=desktop.actions, results=desktop.results,
                    requests=desktop.requests, intent_calls=desktop.intent_calls,
                    success=desktop.results == expected, source=source, simulated=True,
                )))
                if ENABLED:
                    assert desktop.results == expected
                    assert desktop.intent_calls == int(bool(text))
                else:
                    assert not desktop.intent_calls
        finally:
            await rt.aclose()
            await base.aclose()
            await model.aclose()
            await pool.aclose()