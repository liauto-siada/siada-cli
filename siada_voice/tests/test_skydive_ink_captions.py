"""Screen overlay commands must stay separate from mouse-driven drawing in apps."""

import asyncio
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from starlette.testclient import TestClient

from skydive_agent.actions.executor import CallbackExecutor, MacOSExecutor
from skydive_agent.actions.parser import LineActionParser, match_instant_partial_prep, parse_action_line
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.skydive_session import MEDIA_HEADER, translate_command_to_skydive
from skydive_agent.api.server import create_app
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult, ScreenFrame


@pytest.mark.parametrize("verb, spellings", [
    ("pen", ("pen", "draw", "ink_pen")),
    ("marker", ("marker", "highlight", "ink_marker")),
])
def test_overlay_strokes(verb, spellings):
    for name in spellings:
        line = f"{name} (10,20) (0.25, 0.80) 720 300 ttl=1200 width=3.25 color=#fF7788"
        cmd = parse_action_line(line)
        assert cmd.verb == verb and cmd.raw == line
        assert cmd.args == {
            "points": [[10, 20], [250, 800], [720, 300]],
            "color": "#fF7788", "width": 3.25, "ttl": 1200,
        }


def test_overlay_palette_and_label_background():
    for color in ("coral", "amber", "sky", "mint", "violet", "white", "ink",
                  "red", "yellow", "blue", "green", "purple", "pink", "orange"):
        cmd = parse_action_line(f'label 12 34 "花瓣" color={color}')
        assert cmd.args == {"x": 12, "y": 34, "text": "花瓣", "color": color, "bg": True}
    assert parse_action_line("label 12 34 hello bg=on").args["bg"] is True


def test_streamed_overlay_text_preserves_apostrophes_spaces_and_literal_options():
    parser = LineActionParser()
    assert parser.feed('annotate (0.125,0.4) "It\'') == []
    label, caption = parser.feed(
        's  花瓣，color=blue" bg=off color=Mint ttl=0\n'
        "subtitle It's  live 直播中 ttl=3000\n"
        r'caption "绘制中 \"花朵\"\n示例 ttl=500"'
    )
    assert label.verb == "label"
    assert label.args == {
        "x": 125, "y": 400, "text": "It's  花瓣，color=blue", "bg": False, "color": "mint", "ttl": 0,
    }
    assert caption.verb == "caption"
    assert caption.args == {"text": "It's  live 直播中", "ttl": 3000}
    assert parser.flush()[0].args == {"text": '绘制中 "花朵"\n示例 ttl=500'}
    assert parse_action_line("label 1 2 It's ready color=#002244").args["text"] == "It's ready"


def test_clear_without_arguments_and_instant_speech_clear():
    for name in ("clear", "clear_ink", "clear_overlay", "clear_draw"):
        cmd = parse_action_line(name)
        assert cmd.verb == "clear" and cmd.args == {}
    for text in (
        "清除画笔", "清除涂鸦", "清空画笔", "清屏画笔", "擦掉画", "清空字幕",
        "请帮我清空画笔。", "clear ink", "Clear drawing!", "clear overlay",
    ):
        cmd = match_instant_partial_prep(text)
        assert cmd.verb == cmd.raw == "clear" and cmd.args == {}
    for text in ("clear", "clear history", "don't clear ink", "clear ink and delete files",
                 "清空", "别清空画笔", "清空画笔并发送邮件", "打开浏览器并清空历史"):
        assert match_instant_partial_prep(text) is None


def test_incomplete_or_invalid_overlay_commands_do_not_execute():
    for line in (
        "clear history", "pen 1 2", "marker 1 2 3 4 5", "pen 1 2 3 4 color=#123",
        "marker 1 2 3 4 width=NaN", "pen 1 2 3 4 width=0", "label inf 2 title",
        "label 1 2", 'label 1 2 ""', 'label 1 2 "花" bg=maybe', 'caption ""', "caption",
        'caption "花" ttl=-1',
    ):
        assert parse_action_line(line) is None, line


def test_macos_executor_does_not_request_quartz_for_overlays(monkeypatch):
    executor = MacOSExecutor()

    def unexpected(*args, **kwargs):
        pytest.fail("An overlay tried to use Quartz")

    monkeypatch.setattr("skydive_agent.actions.executor.check_macos_permissions", unexpected)
    monkeypatch.setattr(executor, "_exec_quartz_sync", unexpected)
    for line in ("pen 1 2 3 4", "marker 2 3 4 5", 'label 1 2 "title"', 'caption "live"', "clear"):
        cmd = parse_action_line(line)
        result = asyncio.run(executor.execute(cmd, None))
        assert result.command == cmd and result.ok and not result.simulated


_FLOWER = (
    "highlight (0,0) (200,120) color=amber width=18 ttl=1200\n"
    "draw 200 120 400 300 color=#aBCDef width=4.5\n"
    'annotate 400 300 "It\'s 花瓣" color=mint bg=off ttl=780\n'
    'subtitle "春天到了" ttl=2400\n'
)


def test_overlay_wire_lines_round_trip_without_pointer_targets():
    frame = ScreenFrame(jpeg_bytes=b"", width=800, height=500)
    for line in (_FLOWER + "clear_ink").splitlines():
        cmd = parse_action_line(line)
        wire, target = translate_command_to_skydive(cmd, frame, coord_space="pixel")
        assert target is None
        assert wire.split()[0] == cmd.verb
        assert parse_action_line(wire).args == cmd.args
    pen = parse_action_line("pen 0 0 500 500 1000 1000 width=3")
    wire, target = translate_command_to_skydive(pen, frame, coord_space="normalized")
    assert target is None
    assert parse_action_line(wire).args == {"points": [[0, 0], [400, 250], [799, 499]], "width": 3}


class _ScriptedLLM:
    def __init__(self, *turns):
        self.turns = iter(turns)
        self.calls = []
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def stream_fast_action(self, messages):
        self.calls.append("fast")
        for line in next(self.turns).splitlines(keepends=True):
            yield line
            await asyncio.sleep(0)

    async def reflect_low_thinking(self, messages):
        self.calls.append("reflect")
        return LLMCallResult(content='{"task_completed":true,"should_continue":false,"next_action_plan":""}')


def _runtime(tmp_path, *turns, **kwargs):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.context.runs_dir = str(tmp_path)
    cfg.agent.reflect_mode = "always"
    cfg.agent.dry_run = True
    cfg.agent.auto_capture_screen = False
    return SkyDiveRuntime(cfg, llm=_ScriptedLLM(*turns), asr=MockASR(), **kwargs)


def _jpeg():
    buf = BytesIO()
    Image.new("RGB", (800, 500), "gray").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.parametrize("has_frame", [True, False])
@pytest.mark.parametrize("mode", ["drive", "dry-run"])
@pytest.mark.parametrize("coord_space", ["pixel", "normalized"])
def test_session_streams_ink_without_mouse_or_ack(tmp_path, monkeypatch, has_frame, mode, coord_space):
    rt = _runtime(tmp_path, _FLOWER + "clear")
    rt.cfg.agent.coord_space = coord_space
    local = AsyncMock(side_effect=AssertionError("Unexpected local execution"))
    capture = Mock(return_value=ScreenFrame(jpeg_bytes=_jpeg(), width=800, height=500))
    monkeypatch.setattr("skydive_agent.api.skydive_session.sys", Mock(platform="darwin"))
    monkeypatch.setattr(MacOSExecutor, "execute", local)
    monkeypatch.setattr("skydive_agent.api.skydive_session.capture_macos_screen", capture)
    events = []
    with TestClient(create_app(runtime=rt)) as client, client.websocket_connect("/v1/session") as ws:
        ws.send_json({"type": "session.create", "data": {"mode": mode, "drive_consent": True}})
        assert ws.receive_json()["type"] == "session.created"
        if has_frame:
            ws.send_bytes(MEDIA_HEADER.pack(1, 0.1, 7) + _jpeg())
        ws.send_json({"type": "input.text.append", "data": {"text": "在屏幕上画一朵花"}})
        while True:
            event = ws.receive_json()
            kind, data = event["type"], event["data"]
            assert kind not in ("error", "computer.commands", "say"), event
            if kind == "ink.draw":
                events.append(data)
            if kind == "task.updated" and data["state"] != "active":
                assert data["state"] == "done"
                break

    local.assert_not_awaited()
    assert capture.call_count == int(not has_frame and mode == "drive")
    assert rt.llm.calls == ["fast"]
    assert [e["shape"] for e in events] == ["marker", "pen", "label", "caption", "clear"]
    marker, pen, label, caption, clear = events
    assert [e["color"] for e in events[:3]] == ["amber", "#aBCDef", "mint"]
    assert [e.get("ttl_ms", 0) for e in events[:4]] == [1200, 0, 780, 2400]
    w, h = (800, 500) if has_frame or mode == "drive" else (896, 560)
    dims = {"frame_w": w, "frame_h": h}
    if coord_space == "pixel":
        a, b = [200, 120], [400, 300]
        na, nb = [200 / w, 120 / h], [400 / w, 300 / h]
    else:
        na, nb = [0.2, 0.12], [0.4, 0.3]
        a, b = ([160, 60], [320, 150]) if w == 800 else ([179, 67], [358, 168])
    assert marker["params"] == {**dims, "points": [[0, 0], a], "norm_points": [[0, 0], na], "width": 18}
    assert pen["params"] == {**dims, "points": [a, b], "norm_points": [na, nb], "width": 4.5}
    assert label["params"] == {
        **dims, "x": b[0], "y": b[1], "nx": nb[0], "ny": nb[1], "text": "It's 花瓣", "bg": False,
    }
    assert caption["params"] == {"text": "春天到了"}
    assert clear["params"] == {}


@pytest.mark.parametrize("footer", ['done "drawn"', "done", ""])
def test_overlay_only_turn_finishes_without_reflection_or_recapture(tmp_path, footer):
    frames = Mock(return_value=ScreenFrame(jpeg_bytes=_jpeg(), width=800, height=500))
    rt = _runtime(tmp_path, _FLOWER + footer, frame_provider=frames)
    result = asyncio.run(rt.submit_text("在屏幕上画一朵花"))
    assert result["status"] == "completed" and len(result["steps"]) == 1
    assert rt.llm.calls == ["fast"] and result["steps"][0]["reflection"] is None
    assert [cmd.verb for cmd in rt.executor.executed[:4]] == ["marker", "pen", "label", "caption"]
    if footer == 'done "drawn"':
        assert rt.executor.executed[4].verb == "done"
    frames.assert_called_once()


@pytest.mark.parametrize("source", ["text", "voice", "partial"])
def test_clear_skips_llm_and_capture(tmp_path, source):
    frames = Mock()
    rt = _runtime(tmp_path, frame_provider=frames)
    rt.llm.detect_max_model_len = AsyncMock()
    if source == "partial":
        result = asyncio.run(rt.submit_partial_speech("清空画笔", wait=True))
        assert result["status"] == "early_acted"
    else:
        result = asyncio.run(rt.submit_text("clear ink", source=source))
        assert result["status"] == "completed"
    rt.llm.detect_max_model_len.assert_not_awaited()
    assert not rt.llm.calls
    assert [cmd.raw for cmd in rt.executor.executed] == ["clear"]
    frames.assert_not_called()


def test_overlay_allowed_during_partial_speech(tmp_path):
    rt = _runtime(tmp_path, 'caption "绘制中"')
    result = asyncio.run(rt.submit_partial_speech("给屏幕打字幕", wait=True))
    assert result["status"] == "early_acted" and rt.llm.calls == ["fast"]
    assert [cmd.verb for cmd in rt.executor.executed] == ["caption"]


@pytest.mark.parametrize("scenario", ["previous_gui_action", "overlay_error", "escalate"])
def test_overlay_does_not_suppress_required_reflection(tmp_path, scenario):
    async def execute(cmd, frame):
        if scenario == "overlay_error" and cmd.verb == "pen":
            return ActionResult(command=cmd, ok=False, error="failed to draw")
        return ActionResult(command=cmd)

    first = ["click 30 40"] if scenario == "previous_gui_action" else []
    footer = 'escalate "check files"' if scenario == "escalate" else 'done "drawn"'
    rt = _runtime(tmp_path, *first, _FLOWER + footer, executor=CallbackExecutor(execute))
    result = asyncio.run(rt.submit_text("draw and verify"))
    assert result["status"] == "completed"
    assert rt.llm.calls == ["fast"] * (len(first) + 1) + ["reflect"]


def test_styled_circle_and_ellipse_convert_to_overlay_polylines():
    plain_c = parse_action_line("circle 448 210 18 36")
    assert plain_c is not None and plain_c.verb == "circle"
    plain_e = parse_action_line("ellipse 448 160 22 40 30")
    assert plain_e is not None and plain_e.verb == "ellipse"

    styled_c = parse_action_line("circle 448 210 18 24 color=amber width=6 ttl=12000")
    assert styled_c is not None and styled_c.verb == "pen"
    assert styled_c.args["color"] == "amber" and styled_c.args["width"] == 6.0 and styled_c.args["ttl"] == 12000
    assert len(styled_c.args["points"]) == 25

    styled_e = parse_action_line("ellipse 448 160 22 40 30 color=coral width=20 ttl=12000")
    assert styled_e is not None and styled_e.verb == "pen"
    assert styled_e.args["color"] == "coral" and styled_e.args["width"] == 20.0 and styled_e.args["ttl"] == 12000
    assert len(styled_e.args["points"]) == 25

    kw_e = parse_action_line("ellipse 448 160 22 40 angle=30 color=rose width=18")
    assert kw_e is not None and kw_e.verb == "pen" and kw_e.args["color"] == "rose" and len(kw_e.args["points"]) == 25

    dsml_p = parse_action_line('<｜DSML｜ invoke name="pen" 448 330 448 210 color=mint width=5 ttl=6000</｜DSML｜ parameter>')
    assert dsml_p is not None and dsml_p.verb == "pen" and dsml_p.args["color"] == "mint"


def test_ink_payload_scales_downscaled_model_frame_and_accepts_extended_colors():
    from skydive_agent.api.skydive_session import _build_ink_stroke, _ink_payload

    app_frame = ScreenFrame(jpeg_bytes=b"", width=1470, height=956)
    model_frame = ScreenFrame(jpeg_bytes=b"", width=896, height=583)
    for col in ("gold", "emerald", "rose", "cyan", "gray", "black"):
        cmd = parse_action_line(f"pen 448 291 896 583 color={col} width=5")
        assert cmd is not None and cmd.args["color"] == col

    pen = parse_action_line("pen 448 291 896 583 color=rose width=5")
    payload = _ink_payload(pen, app_frame, "pixel", model_frame=model_frame)
    assert payload["params"]["frame_w"] == 1470 and payload["params"]["frame_h"] == 956
    assert payload["params"]["points"][0] == [735, 477]
    assert payload["params"]["points"][1] == [1469, 955]
    assert payload["params"]["norm_points"][0] == pytest.approx([0.5, 291 / 583])

    circ = parse_action_line("circle 448 291 20 16")
    pts, c_col, fw, fh = _build_ink_stroke(circ, app_frame, "pixel", model_frame=model_frame)
    assert (fw, fh, c_col) == (1470, 956, "gold")
    assert pts[0][0] == pytest.approx(735 + 20 * (1470 / 896), abs=0.5)


def test_resilient_pen_and_overlay_syntax_variants():
    """SVG path prefixes, arrows, inline comments, `line` alias, px/ms units, and natural colors must parse."""
    cases = [
        ("pen 610 420 L590 445 color=ink width=4 ttl=20000", "pen", "ink", [[610, 420], [590, 445]]),
        ("pen M 610 420 L 590 445 color=ink width=4", "pen", "ink", [[610, 420], [590, 445]]),
        ("pen 610 420 -> 590 445 color=coral width=5", "pen", "coral", [[610, 420], [590, 445]]),
        ("pen 610 420 590 445 color=ink width=4px ttl=15000ms # left leg", "pen", "ink", [[610, 420], [590, 445]]),
        ("line 610 420 590 445 color=brown width=4", "pen", "brown", [[610, 420], [590, 445]]),
        ("pen 100 200 300 400 color=#162235 width=4 # hex outline", "pen", "#162235", [[100, 200], [300, 400]]),
    ]
    for raw, verb, color, pts in cases:
        cmd = parse_action_line(raw)
        assert cmd is not None, f"Failed to parse: {raw}"
        assert cmd.verb == verb and cmd.args["color"] == color and cmd.args["points"] == pts


def test_multiline_dsml_and_flower_instant_clear():
    from skydive_agent.actions.parser import LineActionParser, match_instant_clear

    p = LineActionParser()
    xml = (
        "<｜DSML｜ calls>\n"
        '<｜DSML｜ invoke name="click">\n'
        '<｜DSML｜ parameter name="x" string="false">598</｜DSML｜ parameter>\n'
        '<｜DSML｜ parameter name="y" string="false">194</｜DSML｜ parameter>\n'
        "</｜DSML｜ invoke>\n"
        "</｜DSML｜ calls>\n"
    )
    cmds = p.feed(xml) + p.flush()
    assert len(cmds) == 1 and cmds[0].verb == "click" and cmds[0].args["x"] == 598 and cmds[0].args["y"] == 194

    for phrase in ("清除这朵花。", "帮我擦掉这幅画", "清掉画笔"):
        c = match_instant_clear(phrase)
        assert c is not None and c.verb == "clear", f"Expected instant clear for {phrase!r}"
