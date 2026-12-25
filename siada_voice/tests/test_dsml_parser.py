import asyncio
import json
import time

import pytest

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.actions.parser import LineActionParser, parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult

URL = "https://example.com"
BARS = ("｜", "｜｜", "|", "||")


def invoke(verb, bar="｜｜", **params):
    tag = f"{bar}DSML{bar}"
    return "\n".join([
        f'<{tag} invoke name="{verb}">',
        *(f'<{tag} parameter name="{key}" string="true">{value}</{tag} parameter>'
          for key, value in params.items()),
        f"</{tag} invoke>",
    ])


def payload(bar):
    tag = f"{bar}DSML{bar}"
    return f"<{tag} calls>\n{invoke('open_url', bar, url=URL)}\n</{tag} calls>"


def signature(cmd):
    return cmd.verb, cmd.args, cmd.raw


def plain(line):
    return signature(parse_action_line(line))


def parse(*chunks):
    parser = LineActionParser()
    commands = [cmd for chunk in chunks for cmd in parser.feed(chunk)]
    commands.extend(parser.flush())
    assert parser.flush() == []
    return list(map(signature, commands))


@pytest.mark.parametrize("bar", BARS)
def test_d01_all_split_points(bar):
    data = payload(bar)
    expected = [plain(f'open_url "{URL}"')]
    assert parse(data) == parse(*data) == expected
    for i in range(1, len(data)):
        assert parse(data[:i], data[i:]) == expected


def test_d02_legacy_forms():
    for tag in ("｜DSML｜", "|DSML｜", "||DSML||"):
        pen = f'<{tag} invoke name="pen" 448 330 448 210 color=mint</{tag} parameter>'
        assert parse(pen) == [plain("pen 448 330 448 210 color=mint")]
    assert parse(invoke("click", "｜", x=598, y=194), '\ntype "hello"') == [
        plain("click 598 194"), plain('type "hello"'),
    ]


def test_d03_crlf_and_no_final_newline():
    assert parse("\r\n\r\n" + payload("||").replace("\n", "\r\n")) == [
        plain(f'open_url "{URL}"')
    ]


def test_d04_order_and_compact_calls():
    data = payload("｜｜").replace("calls>\n", "calls>\n" + invoke("open_app", app="Browser") + "\n")
    expected = [plain('open_app "Browser"'), plain(f'open_url "{URL}"')]
    assert parse(data) == parse(data.replace("\n", "")) == expected


def test_d05_literal_text():
    text = '  a || b ｜｜ “DSML” "quotes" \\n\n\n<｜DSML｜ example>\n' + invoke("clear") + "  "
    assert parse(invoke("type", text=text))[0][1] == {"text": text}
    literal = 'type "a || b <｜DSML｜ calls> ｜｜"'
    assert parse(literal) == [("type", {"text": literal[6:-1]}, literal)]


@pytest.mark.parametrize("bad", [
    invoke("open_url", url=URL).rsplit("\n", 1)[0],
    invoke("open_url", url=URL).split("</", 1)[0],
    '<｜｜DSML｜｜ invoke name="clear">',
    invoke("open_url"), invoke("open_url", app="Browser"),
    invoke("unknown", text="ignored"), invoke("open_url", url="  "),
    invoke("click", x="inf", y=1), payload("|||"), payload("｜｜｜"),
    invoke("open_url", url=URL, text="ambiguous"),
])
def test_d06_reject_and_recover(bad):
    assert parse(bad) == []
    assert parse(payload("|"), "\n", bad, "\n", invoke("click", x=1, y=2)) == [
        plain(f'open_url "{URL}"'), plain("click 1 2"),
    ]


def test_d07_interrupted_response():
    first = LineActionParser()
    sent = first.feed(payload("||") + '\n<||DSML|| invoke name="type">\npartial')
    assert list(map(signature, sent)) == [plain(f'open_url "{URL}"')]
    assert parse(invoke("click", x=1, y=2)) == [plain("click 1 2")]
    assert first.flush() == first.flush() == []
    assert first.incomplete_blocks == 1


def test_rejection_counts_and_closed_clear():
    parser = LineActionParser()
    assert parser.feed(invoke("open_url") + '\n<||DSML|| invoke name="clear">\n') == []
    assert parser.invalid_blocks == 1
    assert list(map(signature, parser.feed("</||DSML|| invoke>\n"))) == [plain("clear")]
    assert parser.flush() == []
    assert parser.incomplete_blocks == 0


@pytest.mark.parametrize("bar", BARS)
def test_d08_first_response_dispatch(tmp_path, bar):
    events = []
    marks = {}

    class Model:
        last_usage = {}
        last_ttft_ms = 1

        async def stream_fast_action(self, messages):
            events.append("fast")
            for char in payload(bar):
                yield char
            marks["end"] = time.perf_counter()

        async def reflect_low_thinking(self, messages):
            events.append("verify")
            return LLMCallResult(content=json.dumps({
                "task_completed": True, "should_continue": False,
                "next_action_plan": "", "reason": "done", "confidence": 0.99,
            }), elapsed_ms=1)

    async def execute(cmd, frame):
        marks.setdefault("dispatch", time.perf_counter())
        events.append((cmd.verb, cmd.args))
        return ActionResult(command=cmd, ok=True, simulated=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.fast_burst_max_steps = 1
    runtime = SkyDiveRuntime(
        cfg, llm=Model(), asr=MockASR(), executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="dsml"),
    )
    result = asyncio.run(runtime.submit_text("visit example", wait=True))
    if "dispatch" in marks:
        print(bar, "dispatch_ms", (marks["dispatch"] - marks["end"]) * 1000)
    assert events == ["fast", ("open_url", {"text": URL}), "verify"]
    assert result["status"] == "completed"