from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agents.usage import Usage
from openai.types.responses.response_usage import ResponseUsage

from siada.entrypoint.interaction.turn.conversation_turn import ConversationTurn


@pytest.fixture
def turn():
    turn = ConversationTurn.__new__(ConversationTurn)
    turn.config = SimpleNamespace(
        io=SimpleNamespace(acp_enabled=True),
        llm_config=SimpleNamespace(model_name="synthetic", context_window=500_000),
    )
    turn.session = SimpleNamespace(state=SimpleNamespace(usage=None))
    turn._send_lifecycle_event = Mock()
    return turn


@pytest.mark.parametrize(
    ("input_tokens", "cache_read", "cache_write", "total_tokens", "context_size"),
    [
        pytest.param(4, 0, 30_572, 30_827, 30_576, id="claude-cold-cache"),
        pytest.param(2, 30_572, 1_903, 32_728, 32_477, id="claude-mixed-cache"),
        pytest.param(75, 25, 0, 351, 100, id="responses-or-gemini-normalized"),
        pytest.param(100, 25, 0, 351, 100, id="chat-inclusive"),
        pytest.param(75, 25, 20, 351, 100, id="write-already-included"),
        pytest.param(75, 25, 0, 0, 100, id="incomplete-total"),
    ],
)
def test_print_context_usage_uses_full_input_without_output(
    turn, input_tokens, cache_read, cache_write, total_tokens, context_size,
):
    usage = ResponseUsage(
        input_tokens=input_tokens,
        output_tokens=251,
        total_tokens=total_tokens,
        input_tokens_details={"cached_tokens": cache_read, "cache_write_tokens": cache_write},
        output_tokens_details={"reasoning_tokens": 100},
    )

    turn._print_context_usage(usage=usage)

    event = turn._send_lifecycle_event.call_args.args[0]
    assert event["type"] == "token_usage"
    assert event["context_size"] == context_size
    assert event["context_max"] == 500_000
    assert event["message"] == f"{context_size:,} / 500,000 tokens"


def test_print_context_usage_uses_persisted_usage_when_event_has_none(turn):
    turn.session.state.usage = Usage(
        requests=1, input_tokens=4, output_tokens=251, total_tokens=30_827,
        input_tokens_details={"cached_tokens": 0, "cache_write_tokens": 30_572},
    )

    turn._print_context_usage()

    assert turn._send_lifecycle_event.call_args.args[0]["context_size"] == 30_576
