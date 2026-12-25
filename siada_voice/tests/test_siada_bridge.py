import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import httpx
from pathlib import Path
from unittest.mock import patch

from skydive_agent import voice_timing as timing
from skydive_agent.audio.asr import DynamicASR, make_asr
from skydive_agent.config import ASRConfig, LLMConfig
from skydive_agent.llm.client import UnifiedDualModeLLM
from skydive_agent.llm.siada_bridge import SiadaProviderBridge


class SiadaBridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.command = Path(self.directory.name) / "siada-cli"
        self.bridge = SiadaProviderBridge()
        self.addAsyncCleanup(self.bridge.aclose)
        self.env = patch.dict(os.environ, {"SIADA_VOICE_CLI": str(self.command)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def make_cli(self, code):
        self.command.write_text(f"#!{sys.executable}\n" + code)
        self.command.chmod(0o700)

    async def test_independent_fast_and_slow_slots(self):
        self.make_cli('''
import json, sys, time
from pathlib import Path
print(json.dumps({"type":"ready","version":1}), flush=True)
for line in sys.stdin:
    p = json.loads(line)
    if p["messages"]:
        Path(__file__).with_suffix(".busy").touch()
        time.sleep(30)
    print(json.dumps({"type":"delta","text":"IGNORE"}), flush=True)
    print(json.dumps({"type":"done"}), flush=True)
''')
        busy = self.command.with_suffix(".busy")

        async def respond(request):
            if json.loads(request.content)["messages"]:
                busy.touch()
                await asyncio.Event().wait()
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"IGNORE"}}]}\n\ndata: [DONE]\n')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as pool:
            for source in ("siada", "custom"):
                root = UnifiedDualModeLLM(LLMConfig(source=source), http_client=pool)
                a, b = root.for_slot("a"), root.for_slot("b")
                a._dedup_checked = b._dedup_checked = True
                try:
                    for slow in (False, True):
                        busy.unlink(missing_ok=True)
                        messages = [{"role": "user", "content": "waiting"}]
                        call = a.reflect_low_thinking(messages) if slow else anext(a.stream_fast_action(messages))
                        task = asyncio.create_task(call)
                        try:
                            async with asyncio.timeout(5):
                                while not busy.exists():
                                    if task.done():
                                        await task
                                        self.fail("executor did not block")
                                    await asyncio.sleep(.005)
                                stream = b.stream_fast_action([])
                                self.assertEqual(await anext(stream), "IGNORE")
                                await stream.aclose()
                                self.assertFalse(task.done())
                        finally:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                finally:
                    await asyncio.gather(a.aclose(), b.aclose(), root.aclose())

    async def test_old_cli_returns_clear_version_error(self):
        self.make_cli('print("usage: siada-cli")\n')
        with self.assertRaisesRegex(RuntimeError, "版本不支持语音助手"):
            await self.bridge.status()

    async def test_model_selection_reuses_bridge_and_uses_next_request(self):
        self.make_cli('''
import json, sys
print(json.dumps({"type":"ready","version":1,"capabilities":["model_selection"]}), flush=True)
for line in sys.stdin:
    p = json.loads(line)
    if p["type"] == "model_list":
        print(json.dumps({"type":"done","models":["first","second"]}), flush=True)
        continue
    model = p.get("model", "cli-default")
    if p["type"] == "completion":
        if model == "second":
            assert p["thinking"] is False and "effort" not in p
        print(json.dumps({"type":"delta","text":model}), flush=True)
    print(json.dumps({"type":"done","model":model,"provider":"li"}), flush=True)
''')
        self.assertEqual(await self.bridge.list_models(), ["first", "second"])
        cfg = LLMConfig(source="siada", siada_model="first")
        client = UnifiedDualModeLLM(cfg)
        client.siada_bridge = self.bridge
        self.addAsyncCleanup(client.aclose)
        self.assertEqual([part async for part in client.stream_fast_action([])], ["first"])
        cfg.siada_model = "second"
        cfg.reflect_reasoning_effort = "none"
        self.assertEqual((await client.reflect_low_thinking([])).content, "second")
        cfg.siada_model = ""
        self.assertEqual([part async for part in client.stream_fast_action([])], ["cli-default"])

    async def test_legacy_cli_still_follows_default_but_cannot_override_model(self):
        self.make_cli('''
import json, sys
print(json.dumps({"type":"ready","version":1}), flush=True)
for line in sys.stdin:
    assert json.loads(line) == {"type":"status"}
    print(json.dumps({"type":"done","model":"cli-default","provider":"li"}), flush=True)
''')
        with self.assertRaisesRegex(RuntimeError, "不支持选择语音模型"):
            await self.bridge.status("selected")
        self.assertEqual(await self.bridge.status(), {"model": "cli-default", "provider": "li"})

    async def test_dead_pipe_restarts_once_before_any_output(self):
        marker = str(Path(self.directory.name) / "started")
        self.make_cli(f'''
import json, sys
from pathlib import Path
marker = Path({marker!r})
print(json.dumps({{"type": "ready", "version": 1}}), flush=True)
if not marker.exists():
    marker.touch()
    sys.exit(0)
for line in sys.stdin:
    print(json.dumps({{"type":"done", "model":"test-model", "provider":"li"}}), flush=True)
''')
        self.assertEqual(await self.bridge.status(), {"model": "test-model", "provider": "li"})

    async def test_does_not_replay_partially_streamed_actions(self):
        self.make_cli('''
import json, sys
print(json.dumps({"type": "ready", "version": 1}), flush=True)
sys.stdin.readline()
print(json.dumps({"type": "delta", "text": "click"}), flush=True)
''')
        received = []
        with self.assertRaisesRegex(RuntimeError, "连接已断开"):
            async for delta in self.bridge.request({"type": "completion"}):
                received.append(delta)
        self.assertEqual(received, ["click"])

    async def test_asr_status_and_transcribe_via_dynamic_asr(self):
        self.make_cli('''
import base64, json, sys
print(json.dumps({"type": "ready", "version": 1}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req.get("type") == "asr_status":
        print(json.dumps({"type": "done", "provider": "li"}), flush=True)
    elif req.get("type") == "transcribe":
        raw = base64.b64decode(req["audio_b64"])
        print(json.dumps({"type": "done", "text": f"len={len(raw)}@{req['sample_rate']}", "provider": "li"}), flush=True)
''')
        asr = make_asr(ASRConfig(mode="siada"))
        self.assertIsInstance(asr, DynamicASR)
        self.addAsyncCleanup(asr.aclose)
        self.assertEqual(asr.name, "siada:asr")
        self.assertEqual(await asr.siada_status(), {"provider": "li"})
        ev = await asr.transcribe(b"\x01\x02" * 400, 16000)
        self.assertEqual(ev.text, "len=800@16000")
        self.assertTrue(ev.is_final)

    async def test_hot_standby_streaming_asr_prewarms_and_streams(self):
        self.make_cli("""
import base64, json, sys
print(json.dumps({"type": "ready", "version": 1}), flush=True)
prewarmed = 0
total = 0
stream_id = 0
for line in sys.stdin:
    req = json.loads(line)
    t = req.get("type")
    if t == "asr_prewarm":
        prewarmed += 1
    elif t == "asr_start":
        stream_id = req["stream_id"]
        total = 0
    elif t == "asr_chunk":
        total += len(base64.b64decode(req["audio_b64"]))
        print(json.dumps({"type": "asr_partial", "stream_id": stream_id, "text": "p%d:%d" % (prewarmed, total), "is_final": False}), flush=True)
    elif t == "asr_end":
        print(json.dumps({"type": "asr_done", "stream_id": stream_id, "text": "f%d:%d" % (prewarmed, total), "provider": "li"}), flush=True)
""")
        asr = make_asr(ASRConfig(mode="siada"))
        self.addAsyncCleanup(asr.aclose)
        self.assertTrue(asr.supports_streaming)

        await asr.prewarm()
        stream = await asr.open_stream(16000)
        await stream.send_chunk(bytes([1, 2]) * 100)
        await stream.finish()
        events = [(text, is_final) async for text, is_final, _ in stream.events()]
        self.assertEqual(events, [("p1:200", False), ("f1:200", True)])
        await asr.close_standby()

    async def test_voice_timings_are_scoped_and_do_not_log_payloads(self):
        self.make_cli("""
import json, re, sys
print(json.dumps({"type": "ready", "version": 1}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    if req["type"] == "asr_start":
        assert re.fullmatch("[0-9a-f]{32}", req["trace_id"])
        trace_id = req["trace_id"]
    elif req["type"] == "asr_end":
        print(json.dumps({"type":"asr_done", "stream_id":req["stream_id"], "text": "private",
            "timing":{"session_source":"warm", "has_final":False, "total_ms":200, "debug":"private"}}), flush=True)
    elif req["type"] == "completion":
        assert req["trace_id"] == trace_id
        print(json.dumps({"type":"done", "timing":{"model_first_text_ms":12, "auth_ms":"private"}}), flush=True)
""")
        trace = timing.VoiceTrace()

        async def run_voice():
            stream = await self.bridge.open_asr_stream()
            await stream.finish()
            self.assertEqual([t async for t, _, _ in stream.events()], ["private"])
            async for _ in self.bridge.request({"type": "completion", "messages": []}):
                pass

        with patch("sys.stdout", new_callable=io.StringIO) as output:
            with timing.bind(trace):
                task = asyncio.create_task(run_voice())
            with timing.bind(timing.VoiceTrace(), partial=True):
                await asyncio.wait_for(task, 5)
        self.assertIsNone(timing.current.get())
        self.assertNotIn("private", output.getvalue())
        events = [json.loads(line.split(" ", 1)[1]) for line in output.getvalue().splitlines()]
        self.assertTrue(all(event["trace_id"] == trace.trace_id and not event["early"] for event in events))
        by_stage = {row["stage"]: row for row in events}
        self.assertEqual(by_stage["cli_asr"]["session_source"], "warm")
        self.assertFalse(by_stage["cli_asr"]["has_final"])
        self.assertEqual(by_stage["cli_fast"]["model_first_text_ms"], 12)
