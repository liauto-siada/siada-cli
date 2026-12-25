"""Tests for automatic LLM failover when the primary endpoint becomes unreachable."""
from __future__ import annotations

import asyncio
import json

import httpx

from skydive_agent.config import LLMConfig, load_config
from skydive_agent.llm.client import UnifiedDualModeLLM


def test_load_config_reads_sibling_env_local_fallback(tmp_path, monkeypatch):
    for k in (
        "SKYDIVE_API_BASE_URL",
        "SKYDIVE_MODEL",
        "SKYDIVE_API_TOKEN",
        "SKYDIVE_FALLBACK_API_BASE_URL",
        "SKYDIVE_FALLBACK_MODEL",
        "SKYDIVE_FALLBACK_API_TOKEN",
    ):
        monkeypatch.delenv(k, raising=False)

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[llm]\nbase_url = "http://127.0.0.1:8002/v1"\nmodel = "primary-m"\n', encoding="utf-8")
    (tmp_path / ".env.local").write_text(
        'SKYDIVE_FALLBACK_API_BASE_URL="https://api.example.com/v1"\n'
        'SKYDIVE_FALLBACK_MODEL="fallback-flash"\n'
        'SKYDIVE_FALLBACK_API_TOKEN="dummy-token-123"\n',
        encoding="utf-8",
    )

    cfg = load_config(cfg_file)
    assert cfg.llm.base_url == "http://127.0.0.1:8002/v1"
    assert cfg.llm.fallback_base_url == "https://api.example.com/v1"
    assert cfg.llm.fallback_model == "fallback-flash"
    assert cfg.llm.fallback_api_key_value == "dummy-token-123"


def test_stream_fast_action_and_reflect_auto_failover_when_primary_offline():
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/_dedup_health"):
            return httpx.Response(404)
        if url.startswith("http://127.0.0.1:19999/"):
            raise httpx.ConnectError("Connection refused", request=request)
        body = json.loads(request.content.decode())
        seen.append((url, body["model"], request.headers.get("Authorization", "")))
        if body.get("stream"):
            sse = (
                'data: {"choices":[{"delta":{"content":"say \\"ok\\"\\ndone \\"ok\\""}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"task_completed": true, "should_continue": false, "next_action_plan": ""}'
                        }
                    }
                ]
            },
        )

    cfg = LLMConfig(
        base_url="http://127.0.0.1:19999/v1",
        model="primary-h800",
        fallback_base_url="https://fallback.example.com/v1",
        fallback_model="fallback-flash",
        fallback_api_key_value="dummy-secret-key",
    )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = UnifiedDualModeLLM(cfg, http_client=client)
            chunks = []
            async for delta in llm.stream_fast_action([{"role": "user", "content": "hi"}]):
                chunks.append(delta)
            assert "say" in "".join(chunks)
            res = await llm.reflect_low_thinking([{"role": "user", "content": "check"}])
            assert '"task_completed": true' in res.content

    asyncio.run(_run())
    assert len(seen) == 2
    assert all(url == "https://fallback.example.com/v1/chat/completions" for url, _, _ in seen)
    assert all(model == "fallback-flash" for _, model, _ in seen)
    assert all(auth == "Bearer dummy-secret-key" for _, _, auth in seen)
