import asyncio
import json
import time

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult


def test_fast_actions_execute_while_stream_is_still_generating(tmp_path):
    marks: dict[str, float] = {}

    class SlowSecondLineLLM:
        def __init__(self):
            self.last_usage = {}
            self.last_ttft_ms = 2.0

        async def stream_fast_action(self, messages):
            yield "click 100 200\n"
            await asyncio.sleep(0.12)
            marks["second_line_yielded"] = time.perf_counter()
            yield 'type "streamed"\n'

        async def reflect_low_thinking(self, messages) -> LLMCallResult:
            return LLMCallResult(
                content=json.dumps({
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "done",
                    "confidence": 0.99,
                }),
                elapsed_ms=5.0,
            )

        async def aclose(self):
            return None

    async def exec_cb(cmd, frame):
        if cmd.verb == "click":
            marks["first_cmd_executed"] = time.perf_counter()
        return ActionResult(command=cmd, ok=True, simulated=True)

    rt = SkyDiveRuntime(
        AppConfig(vad=VADConfig(backend="energy")),
        llm=SlowSecondLineLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(exec_cb),
        history=HistoryStore(tmp_path, session_id="stream-test"),
    )
    res = asyncio.run(rt.submit_text("test streaming dispatch", wait=True))
    assert res["status"] == "completed"
    assert len(res["steps"][0]["actions"]) == 2
    # Proves command #1 executed BEFORE command #2 finished streaming from the model!
    assert marks["first_cmd_executed"] < marks["second_line_yielded"]


def test_drawing_primitives_stroke_circle_and_mouse_hold() -> None:
    from skydive_agent.actions.parser import parse_action_line

    c1 = parse_action_line("stroke 500 400 540 350 580 400 540 450 500 400")
    assert c1 is not None and c1.verb == "stroke"
    assert c1.args["points"] == [[500, 400], [540, 350], [580, 400], [540, 450], [500, 400]]

    c2 = parse_action_line("stroke (100,200) (150,250) (200,200)")
    assert c2 is not None and c2.verb == "stroke"
    assert c2.args["points"] == [[100, 200], [150, 250], [200, 200]]

    c3 = parse_action_line("circle 735 450 45 40")
    assert c3 is not None and c3.verb == "circle"
    assert c3.args == {"cx": 735, "cy": 450, "r": 45, "segments": 40}

    c4 = parse_action_line("mouse_down 300 300")
    c5 = parse_action_line("mouse_up 400 400")
    assert c4 is not None and c4.verb == "mouse_down" and c4.args == {"x": 300, "y": 300}
    assert c5 is not None and c5.verb == "mouse_up" and c5.args == {"x": 400, "y": 400}

    c6 = parse_action_line("ellipse 735 275 34 62 60")
    assert c6 is not None and c6.verb == "ellipse"
    assert c6.args == {"cx": 735, "cy": 275, "rx": 34, "ry": 62, "angle": 60.0, "segments": 36}

    from skydive_agent.actions.executor import _catmull_rom_smooth

    smoothed = _catmull_rom_smooth([(0.0, 0.0), (50.0, 50.0), (100.0, 0.0)])
    assert len(smoothed) > 6 and smoothed[0] == (0.0, 0.0) and smoothed[-1] == (100.0, 0.0)


def test_annotate_pointer_marker_mirrors_overlay_ink_strokes() -> None:
    """Post-action verification frames must mirror desktop overlay ink strokes (`circle`, `ellipse`, `stroke`)."""
    import io
    from PIL import Image
    from skydive_agent.actions.parser import parse_action_line
    from skydive_agent.types import ScreenFrame

    buf = io.BytesIO()
    Image.new("RGB", (600, 400), (20, 24, 32)).save(buf, format="JPEG", quality=80)
    base = ScreenFrame(jpeg_bytes=buf.getvalue(), width=600, height=400, seq=1)

    cmds = [
        parse_action_line("circle 300 180 30"),
        parse_action_line("ellipse 300 110 20 45 0"),
        parse_action_line("stroke 300 210 300 340"),
    ]
    results = [ActionResult(command=c, ok=True) for c in cmds if c is not None]
    annotated, pt = SkyDiveRuntime._annotate_pointer_marker(base, results, coord_space="pixel")
    assert annotated is not None and pt is None
    assert annotated.jpeg_bytes != base.jpeg_bytes
