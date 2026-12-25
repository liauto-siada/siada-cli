"""Offline HTTP-boundary fixtures for goal-verifier cache-prefix regressions."""

from __future__ import annotations

import copy
import json
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from agents.mcp import MCPServerStdio
from mcp.types import Tool as MCPTool
from openai import AsyncOpenAI

from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
from siada.agent_hub.coder.prompt import code_gen_prompt
from siada.config.config_loader import Config, SubAgentConfig
from siada.entrypoint.interaction.running_config import RunningConfig
from siada.foundation.code_agent_context import CodeAgentContext
from siada.models.model_base_config import ModelBaseConfig
from siada.models.model_run_config import ModelRunConfig
from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.responses.responses_model import ResponsesModel
from siada.provider.token_counting import TokenCountingInfo
from siada.services.file_session import FileSession
from siada.services.goal import goal_storage
from siada.services.goal.models import Goal
from siada.services.goal.prompts import build_verifier_request_message
from siada.services.goal.verifier import run_goal_verification
from siada.services.siada_runner import SiadaRunner
from siada.services.skills.models import SkillMetadata, SkillScope
from siada.services.skills.renderer import render_skills_section
from siada.session.session_models import RunningSession
from siada.utils import DirectoryUtils


@dataclass
class GoalRequestPair:
    """Keep raw serialized bodies; ignore only explicitly allowed differences."""

    main: dict[str, Any]
    verifier: dict[str, Any]
    persisted_items: list[dict[str, Any]]
    verification_request: dict[str, Any]
    streaming: bool

    def assert_cache_prefix_matches(self) -> None:
        assert self.main.get("stream", False) is self.streaming, "main stream mode changed"
        assert self.verifier.get("stream", False) is True, "verifier stream mode changed"
        # Verification adds the completed main response and one user request.
        main_input = self.main["input"]
        assert self.verifier["input"][:len(main_input)] == main_input, "input prefix changed"
        wire_prefix = []
        if "instructions" not in self.main:
            developer_message = main_input[0]
            assert developer_message["role"] == "developer"
            assert developer_message["content"]
            wire_prefix = [developer_message]
        assert self.verifier["input"][:-1] == wire_prefix + self.persisted_items, "persisted input changed"
        assert self.verifier["input"][-1] == self.verification_request, "verification request changed"

        excluded = {"input", "stream"}
        main_params = {key: value for key, value in self.main.items() if key not in excluded}
        verifier_params = {key: value for key, value in self.verifier.items() if key not in excluded}
        assert main_params.keys() == verifier_params.keys(), "request parameter keys changed"
        for key in main_params:
            assert main_params[key] == verifier_params[key], f"request parameter changed: {key}"


class GoalRequestFixture:
    """Run real agent/bridge/config/model/SDK paths against a mock HTTP endpoint."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, transport: DefaultResponsesTransport) -> None:
        self.root = root
        self.monkeypatch = monkeypatch
        self.requests: list[dict[str, Any]] = []
        self.provider = SimpleNamespace(
            get_model=lambda name: ResponsesModel(name, transport),
            get_token_counting_info=lambda name: TokenCountingInfo(name, "responses", "siada_responses"),
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/responses"
        body = json.loads(request.content)
        self.requests.append(body)
        index = (len(self.requests) - 1) % 2 + 1
        text = (
            "Synthetic main response."
            if index % 2 else '{"passed": true, "reason": "Synthetic evidence complete", "nextAction": ""}'
        )
        response = {
            "id": f"resp_synthetic_{index}", "created_at": 1, "object": "response",
            "model": body["model"], "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [],
            "output": [
                {"id": f"rs_synthetic_{index}", "type": "reasoning",
                 "summary": [{"type": "summary_text", "text": "Synthetic reasoning."}],
                 "encrypted_content": f"synthetic_encrypted_{index}"},
                {"id": f"msg_synthetic_{index}", "type": "message", "role": "assistant",
                 "status": "completed",
                 "content": [{"type": "output_text", "text": text, "annotations": []}]},
            ],
            "usage": {
                "input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 5},
            },
        }
        if body.get("stream", False):
            event = {"type": "response.completed", "sequence_number": 0, "response": response}
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(200, json=response)

    async def run_pair(
        self, *, model_name: str = "gpt-5.4", streaming: bool = False,
        subagent_enabled: bool = False, activated_skill_names: set[str] | None = None,
        with_mcp: bool = False, with_orca: bool = False, effort: str = "high",
        jsonl: bool = False, workspace: Path | None = None,
    ) -> GoalRequestPair:
        start = len(self.requests)
        workspace = workspace or self.root / f"workspace-{start}"
        workspace.mkdir(exist_ok=True)
        config = RunningConfig(
            llm_config=ModelRunConfig(model_name), io=MagicMock(), workspace=str(workspace),
            agent_name="CodeGenAgent", tracing_disabled=True, auto_compact=False,
        )
        config.llm_config.provider = "default"
        config.llm_config.set_reasoning_effort(effort)
        session = RunningSession(siada_config=config, session_id=f"synthetic-goal-{start}")
        store = FileSession(
            session_id=session.session_id, sessions_dir=str(self.root / "sessions"),
            project_root=str(workspace), model_name=model_name,
        )
        session.state.openai_session = store
        context = CodeAgentContext(
            session=session, root_dir=str(workspace), combined_memory="Synthetic stable memory.",
            preferred_language="zh-CN", subagent_enabled=subagent_enabled,
            activated_skill_names=set(activated_skill_names or ()),
            memory_tools_enabled=False, web_tools_enabled=False,
        )
        context.goal = Goal.create("Complete the synthetic task")
        self.monkeypatch.setattr(
            "siada.config.config_loader.load_conf",
            lambda: Config(sub_agent_config=SubAgentConfig(enabled=subagent_enabled)),
        )
        agent = CodeGenAgent()
        if with_mcp:
            server = MCPServerStdio(params={"command": "never-run"}, name="synthetic-mcp")
            self.monkeypatch.setattr(server, "connect", AsyncMock(side_effect=AssertionError("MCP must stay offline")))
            self.monkeypatch.setattr(server, "list_tools", AsyncMock(return_value=[
                MCPTool(name="mcp_lookup", description="Synthetic MCP lookup.", inputSchema={
                    "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
                }),
            ]))
            agent.mcp_servers = [server]
        if with_orca:
            from siada.services.mcp.orca_connections import OrcaTools

            host = MCPServerStdio(params={"command": "never-run"}, name="synthetic-host")
            agent.mcp_servers.append(OrcaTools(host, [
                MCPTool(name=name, description="Synthetic host tool.", inputSchema={"type": "object"})
                for name in ("read_file", "curr_time", "host_only")
            ]))
        self.monkeypatch.setattr(SiadaRunner, "get_agent", AsyncMock(return_value=agent))
        await store.add_items([
            {"role": "user", "content": "Synthetic earlier task."},
            {"id": "rs_seed", "type": "reasoning", "encrypted_content": "synthetic_seed",
             "summary": [{"type": "summary_text", "text": "Synthetic earlier reasoning."}]},
            {"id": "fc_seed", "type": "function_call", "name": "run_cmd",
             "call_id": "call_seed", "arguments": '{"command": "synthetic"}', "status": "completed"},
            {"type": "function_call_output", "call_id": "call_seed", "output": "Synthetic tool result."},
            {"id": "ap_seed", "type": "apply_patch_call", "call_id": "patch_seed", "status": "completed",
             "operation": {"type": "update_file", "path": "sample.py", "diff": "@@\n-old\n+new"}},
            {"type": "apply_patch_call_output", "call_id": "patch_seed", "status": "completed",
             "output": "Synthetic patch result."},
            {"role": "assistant", "content": "Synthetic earlier response."},
        ])
        if jsonl:
            archived = Goal.create("Synthetic earlier goal")
            archived.verification_results = [{
                "id": "synthetic-verdict", "timestamp": "2026-01-01T00:00:00Z",
                "turns": 1, "outcome": "achieved", "reason": "Synthetic persisted verdict.",
            }]
            goal_storage.append_goal_history(store.session_folder, archived)
            await store.migrate_legacy_context(allow_history_only=True)
            store.migrate_to_jsonl_sync()
            store = FileSession(
                session_id=session.session_id, sessions_dir=store.sessions_dir,
                project_root=str(workspace), model_name=model_name,
            )
            assert store.context_file.suffix == ".jsonl"
            session.state.openai_session = store
        run_config = SiadaRunner._build_run_config(context, session)
        user_input = SiadaRunner._maybe_merge_goal_reminder(context, "Finish the synthetic task.")
        if streaming:
            result = await agent.run_streamed(user_input, context, run_config, store)
            async for _ in result.stream_events():
                pass
        else:
            result = await agent.run(user_input, context, run_config, store)
        assert result.final_output == "Synthetic main response."
        persisted = await store.get_runtime_items()
        verification_request = {
            "role": "user",
            "content": build_verifier_request_message(
                context.goal.objective, status=context.goal.status,
                elapsed_seconds=int(context.goal.elapsed_seconds()),
            ),
        }
        paths = [*store.session_folder.glob("*.json"), *store.session_folder.glob("*.jsonl")]
        before = {path: path.read_bytes() for path in paths}
        verdict = await run_goal_verification(store, context.goal, context)
        assert verdict.passed, verdict.reason
        assert len(self.requests) == start + 2, "unexpected extra model request"
        assert before == {
            path: path.read_bytes()
            for pattern in ("*.json", "*.jsonl") for path in store.session_folder.glob(pattern)
        }
        return GoalRequestPair(
            copy.deepcopy(self.requests[start]), copy.deepcopy(self.requests[start + 1]),
            copy.deepcopy(persisted), verification_request, streaming,
        )


@pytest_asyncio.fixture
async def goal_request_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GoalRequestFixture]:
    """Replace external boundaries only; never mock request builders or Runner."""
    network_attempts = []

    def deny_network(*args, **kwargs):
        network_attempts.append(True)
        raise AssertionError("Goal request fixture must not access the network")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    # Keep optional completion hooks independent of the user's local services.
    monkeypatch.setattr("siada.config.conf_store.get_conf_path", lambda: tmp_path / "conf.yaml")
    monkeypatch.setenv("SIADA_RESPONSES_STRIP_ITEM_IDS", "0")
    monkeypatch.setattr("siada.services.git_snapshot.git_snapshot_enabled", lambda: False)
    monkeypatch.setattr("siada.services.goal.models._now_iso", lambda: "2026-01-01T00:00:00Z")
    monkeypatch.setattr("siada.agent_hub.coder.code_gen_agent.get_available_lark_tools", lambda: [])
    monkeypatch.setattr("siada.agent_hub.coder.code_gen_agent.get_run_powershell_tool_if_available", lambda: None)

    def model_config(name: str) -> ModelBaseConfig:
        return ModelBaseConfig(
            model_name=name, context_window=128000, max_tokens=1024, parallel_tool_calls=True,
            supports_extra_params=["reasoning_effort"], default_reasoning_effort="high",
        )

    monkeypatch.setattr("siada.models.model_run_config.get_model_config", model_config)
    monkeypatch.setattr("siada.models.model_base_config.get_model_config", model_config)
    monkeypatch.setattr(DirectoryUtils, "get_global_sessions_dir", lambda _: str(tmp_path / "sessions"))
    monkeypatch.setattr(DirectoryUtils, "get_project_temp_dir", lambda _: str(tmp_path / "temp"))
    skills = [
        SkillMetadata(name, "Synthetic skill.", tmp_path / "skills" / name / "SKILL.md", SkillScope.SYSTEM)
        for name in ("sample", "long-horizon")
    ]
    monkeypatch.setattr(code_gen_prompt, "get_username", lambda: "synthetic-user")
    monkeypatch.setattr(code_gen_prompt, "_skills_context_window", lambda _: 128000)
    monkeypatch.setattr(code_gen_prompt, "get_agents_section", lambda _: "# AGENT TYPES\n- reviewer: Synthetic agent.")
    monkeypatch.setattr(code_gen_prompt, "get_skills_section", lambda cwd, **kw: render_skills_section(skills, **kw))
    transport = DefaultResponsesTransport()
    fixture = GoalRequestFixture(tmp_path, monkeypatch, transport)
    for module in ("siada.services.siada_runner", "siada.services.sub_agent_run_config", "siada.provider.provider_factory"):
        monkeypatch.setattr(f"{module}.get_provider", lambda _: fixture.provider)
    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(fixture.respond)),
    ) as client:
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        yield fixture
    await transport.aclose()
    assert not network_attempts, "an offline boundary attempted a real connection"
