"""Keep the optional A2A transport out of normal CLI and provider imports."""

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent


def test_native_providers_work_without_litellm():
    code = dedent("""
        import asyncio
        import importlib.util
        import sys

        class NoLiteLLM:
            def find_spec(self, fullname, *args):
                if fullname.split('.')[0] == 'litellm':
                    raise AssertionError('Unexpected LiteLLM import: ' + fullname)

        sys.meta_path.insert(0, NoLiteLLM())
        from siada.entrypoint import siadahub
        from siada.agent_hub.context_filter.message_history_capture_filter import MessageHistoryCaptureFilter
        from siada.provider.provider_factory import get_provider, provider_runtime
        from siada.provider.client_factory import simple_completion

        MessageHistoryCaptureFilter()
        async def check():
            async with provider_runtime():
                providers = ['default']
                if importlib.util.find_spec('siada.internal'):
                    providers.append('li')
                for name in providers:
                    provider = get_provider(name)
                    for model in ('claude-sonnet-4-6', 'gemini-2.5-pro', 'gpt-5.4', 'gpt-4o', 'codex-mini-latest'):
                        provider.get_model(model)
        asyncio.run(check())
        assert 'litellm' not in sys.modules
    """)
    subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2], timeout=60,
        env={**os.environ, "API_KEY": "synthetic", "BASE_URL": "https://synthetic.invalid/v1"},
        check=True,
    )