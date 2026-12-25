"""Streaming line-by-line parser for computer-use commands (0..1000 normalized grid)."""
from __future__ import annotations

import json
import math
import re
import shlex

from ..types import ActionCommand

_STRING_VERBS = {"say", "reply", "answer", "popup", "speak", "type", "open_app", "open_url", "done", "escalate", "plan"}
_PREFIX_RE = re.compile(r"^(?:[-*•>]+\s*|\d+[.)]\s+|`+)")
_DSML = r"(?:｜｜DSML｜｜|\|\|DSML\|\||[｜|]DSML[｜|])"
_INVOKE = rf"""<{_DSML}\s*invoke\s+name=(?P<quote>["'])(?P<verb>[A-Za-z_]+)(?P=quote)"""
_DSML_INLINE_RE = re.compile(
    rf"{_INVOKE}\s*(?P<closed>>)?\s*(?P<args>[^<>\s][^<>]*?)\s*"
    rf"</{_DSML}\s*(?(closed)invoke|(?:parameter|invoke))\s*>"
)
_DSML_BOUNDARY_RE = re.compile(
    rf"{_INVOKE}\s*>|</{_DSML}\s*invoke\s*>|</?{_DSML}\s*(?P<calls>calls)\s*>"
    rf"|<{_DSML}\s*(?P<param>parameter)\s+[^<>]+>|</{_DSML}\s*(?P<end_param>parameter)\s*>"
)
_DSML_PARAM_RE = re.compile(
    rf"""<{_DSML}\s*parameter\s+name=(["'])([A-Za-z_][A-Za-z_0-9]*)\1[^<>]*>(.*?)</{_DSML}\s*parameter\s*>""",
    re.DOTALL,
)


_OVERLAY_ALIASES = {
    "draw": "pen", "ink_pen": "pen", "line": "pen", "polyline": "pen", "curve": "pen",
    "highlight": "marker", "ink_marker": "marker",
    "annotate": "label", "subtitle": "caption",
    "clear_ink": "clear", "clear_overlay": "clear", "clear_draw": "clear",
}
_OVERLAY_OPTIONS = {
    "pen": {"color", "width", "ttl"},
    "marker": {"color", "width", "ttl"},
    "label": {"color", "bg", "ttl"},
    "caption": {"ttl"},
    "clear": set(),
}
_INK_COLORS = {
    "coral", "amber", "sky", "mint", "violet", "white", "ink",
    "red", "crimson", "maroon", "yellow", "blue", "green", "lime", "purple",
    "pink", "magenta", "orange", "peach", "gold", "emerald", "rose",
    "cyan", "teal", "indigo", "navy", "brown", "chocolate", "tan", "beige", "cream",
    "gray", "grey", "silver", "black",
}


def _clamp(raw: str) -> int:
    cleaned = raw.strip().strip("(),[]")
    return max(0, min(10_000, int(round(float(cleaned)))))


def _parse_xy(raw_x: str, raw_y: str) -> tuple[int, int]:
    sx = raw_x.strip().strip("(),[]")
    sy = raw_y.strip().strip("(),[]")
    fx, fy = float(sx), float(sy)
    # Handle 0..1 fractional coordinates if a model emits decimals like `0.52 0.38`
    if "." in sx and "." in sy and 0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0:
        fx *= 1000.0
        fy *= 1000.0
    return max(0, min(10_000, int(round(fx)))), max(0, min(10_000, int(round(fy))))


def _clean_line(raw: str) -> str:
    s = raw.strip()
    if inline := _DSML_INLINE_RE.fullmatch(s):
        s = f"{inline['verb']} {inline['args']}"
    for a, b in (("“", '"'), ("”", '"'), ("„", '"'), ("‘", "'"), ("’", "'")):
        s = s.replace(a, b)
    s = _PREFIX_RE.sub("", s).strip()
    while s.endswith("`"):
        s = s[:-1].strip()
    return s


def _unquote(s: str) -> str:
    t = s.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'"):
        inner = t[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\'", "'")
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\\\", "\\")
        )
    return t


def _strip_inline_comment(body: str) -> str:
    """Strip trailing `# ...` comments outside quoted strings (preserving `#RRGGBB` hex colors)."""
    in_quote: str | None = None
    for idx, ch in enumerate(body):
        if in_quote:
            if ch == in_quote and (idx == 0 or body[idx - 1] != "\\"):
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#" and (idx == 0 or body[idx - 1].isspace()):
            return body[:idx].rstrip()
    return body


def _parse_overlay_options(body: str, allowed: set[str]) -> tuple[str, dict] | None:
    """Peel trailing key=value overlay options from the right (stops at closing quotes)."""
    body = _strip_inline_comment(body)
    args: dict = {}
    while body and not body.endswith(('"', "'")):
        pieces = body.rsplit(None, 1)
        key, sep, value = pieces[-1].partition("=")
        key = key.lower()
        if not sep or key not in allowed:
            break
        if len(pieces) < 2 or key in args:
            return None
        body = pieces[0]
        if key == "color":
            if value.lower() in _INK_COLORS:
                value = value.lower()
            elif not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                return None
            args[key] = value
        elif key == "width":
            raw_w = value.lower().removesuffix("px")
            width = float(raw_w)
            if not math.isfinite(width) or width <= 0:
                return None
            args[key] = width
        elif key == "ttl":
            raw_t = value.lower().removesuffix("ms")
            ttl = int(round(float(raw_t)))
            if ttl < 0:
                return None
            args[key] = ttl
        elif key == "bg":
            if value.lower() not in ("on", "off"):
                return None
            args[key] = value.lower() == "on"
    return body, args


def _sample_overlay_shape(verb: str, body: str, line: str) -> ActionCommand | None:
    """If a model emits `circle`/`ellipse` WITH overlay options (`color=`/`width=`/`ttl=`),
    convert it into a smooth closed `pen`/`marker` overlay polyline so it renders on the
    transparent GPU canvas instead of dragging the OS mouse or getting dropped."""
    parsed = _parse_overlay_options(body, {"color", "width", "ttl"})
    if parsed is None:
        return None
    coord_body, opts = parsed
    if not opts:
        return None
    raw_tokens = [p for tok in coord_body.split() for p in re.split(r"[,;]+", tok) if p.strip().strip("()[]")]
    nums: list[str] = []
    for tok in raw_tokens:
        t = tok.strip().strip("()[]")
        if "=" in t:
            k, v = t.split("=", 1)
            if k.lower() in ("cx", "cy", "x", "y", "r", "rx", "ry", "angle", "deg", "segments", "segs"):
                t = v.strip().strip("()[]")
        if t:
            nums.append(t)
    if verb == "circle" and len(nums) >= 3:
        cx, cy = _parse_xy(nums[0], nums[1])
        r = max(2, min(2000, int(round(float(nums[2].strip("()[]"))))))
        segs = max(12, min(48, int(round(float(nums[3].strip("()[]")))))) if len(nums) >= 4 else 24
        pts = [
            [int(round(cx + r * math.cos(2.0 * math.pi * i / segs))), int(round(cy + r * math.sin(2.0 * math.pi * i / segs)))]
            for i in range(segs + 1)
        ]
    elif verb == "ellipse" and len(nums) >= 4:
        cx, cy = _parse_xy(nums[0], nums[1])
        rx = max(2, min(2000, int(round(float(nums[2].strip("()[]"))))))
        ry = max(2, min(2000, int(round(float(nums[3].strip("()[]"))))))
        angle = float(nums[4].strip("()[]")) if len(nums) >= 5 else 0.0
        segs = max(12, min(48, int(round(float(nums[5].strip("()[]")))))) if len(nums) >= 6 else 24
        rad = math.radians(angle)
        ca, sa = math.cos(rad), math.sin(rad)
        pts = []
        for i in range(segs + 1):
            theta = 2.0 * math.pi * i / segs
            lx, ly = rx * math.cos(theta), ry * math.sin(theta)
            pts.append([int(round(cx + lx * ca - ly * sa)), int(round(cy + lx * sa + ly * ca))])
    else:
        return None
    # Always render styled `circle`/`ellipse` on the opaque `pen` layer so they preserve exact
    # stroke draw order with `pen` lines (instead of getting demoted behind `pen` as translucent marker wash).
    opts["points"] = pts
    return ActionCommand(verb="pen", args=opts, raw=line)


def _parse_overlay(verb: str, body: str, line: str) -> ActionCommand | None:
    if verb == "clear":
        return ActionCommand(verb=verb, args={}, raw=line) if not body else None

    # Peel options from the right. Stop at the closing quote so even literal
    # "ttl=500" inside a subtitle survives, along with spaces and contractions.
    parsed = _parse_overlay_options(body, _OVERLAY_OPTIONS[verb])
    if parsed is None:
        return None
    body, args = parsed

    if verb in ("pen", "marker"):
        # Tolerate SVG path letters (`M 610 420 L 590 445`, `L590`), arrows (`->`), and tuple brackets
        cleaned_body = re.sub(r"->|→", " ", body)
        raw_tokens = [tok for tok in re.split(r"[\s,;，]+", cleaned_body) if tok]
        nums: list[str] = []
        for tok in raw_tokens:
            t = tok.strip("()[]")
            if not t or re.fullmatch(r"[MLQCSZHVmlqcszhv]", t):
                continue
            if re.fullmatch(r"[MLQCSmlqcs][+-]?\d+(?:\.\d+)?", t):
                t = t[1:]
            nums.append(t)
        if len(nums) < 4 or len(nums) % 2:
            return None
        args["points"] = [list(_parse_xy(x, y)) for x, y in zip(nums[::2], nums[1::2])]
    else:
        if verb == "label":
            x, y, body = re.split(r"[\s,;，]+", body, maxsplit=2)
            args["x"], args["y"] = _parse_xy(x, y)
            args.setdefault("bg", True)
        text = _unquote(body)
        if not text.strip():
            return None
        args["text"] = text
    return ActionCommand(verb=verb, args=args, raw=line)


def parse_action_line(raw_line: str) -> ActionCommand | None:
    line = _clean_line(raw_line)
    if not line or line.startswith("#") or line.startswith("```"):
        return None
    if line.startswith("{") and line.endswith("}"):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and isinstance(obj.get("verb"), str):
                verb = obj["verb"].strip().lower()
                return ActionCommand(verb=verb, args={k: v for k, v in obj.items() if k != "verb"}, raw=line)
        except json.JSONDecodeError:
            pass

    # Handle string-argument verbs BEFORE shlex.split so contractions (It's) or unclosed quotes never drop replies!
    parts = line.split(None, 1)
    first_verb = parts[0].lower()
    overlay_verb = _OVERLAY_ALIASES.get(first_verb, first_verb)
    if overlay_verb in _OVERLAY_OPTIONS:
        try:
            return _parse_overlay(overlay_verb, parts[1] if len(parts) == 2 else "", line)
        except (ValueError, OverflowError):
            return None
    if first_verb in ("circle", "ellipse") and len(parts) == 2 and "=" in parts[1]:
        try:
            if (sampled := _sample_overlay_shape(first_verb, parts[1], line)) is not None:
                return sampled
        except (ValueError, OverflowError):
            return None
    if first_verb in _STRING_VERBS and len(parts) == 2:
        text = _unquote(parts[1])
        if text:
            if first_verb in ("say", "reply", "answer", "popup", "speak"):
                norm_verb = "say"
            elif first_verb in ("escalate", "plan"):
                norm_verb = "escalate"
            else:
                norm_verb = first_verb
            return ActionCommand(verb=norm_verb, args={"text": text}, raw=line)
        return None

    try:
        tokens = shlex.split(line)
    except ValueError:
        return None
    if not tokens:
        return None
    verb, rest = tokens[0].lower(), tokens[1:]
    try:
        if verb in ("move", "click", "double_click", "right_click") and len(rest) >= 2:
            x, y = _parse_xy(rest[0], rest[1])
            args = {"x": x, "y": y}
            if verb == "click" and len(rest) >= 3:
                args["button"] = rest[2].lower()
            return ActionCommand(verb=verb, args=args, raw=line)
        if verb == "drag" and len(rest) >= 4:
            x1, y1 = _parse_xy(rest[0], rest[1])
            x2, y2 = _parse_xy(rest[2], rest[3])
            return ActionCommand(
                verb="drag",
                args={"x1": x1, "y1": y1, "x2": x2, "y2": y2},
                raw=line,
            )
        if verb in ("stroke", "polyline", "path", "draw_path") and len(rest) >= 2:
            # Support `stroke x1 y1 x2 y2 ...` AND `stroke (x1,y1) (x2,y2) ...`
            nums: list[str] = []
            for tok in rest:
                for piece in re.split(r"[,;]+", tok):
                    p = piece.strip().strip("()[]")
                    if p:
                        nums.append(p)
            if len(nums) >= 4:
                pts: list[list[int]] = []
                for i in range(0, len(nums) - 1, 2):
                    px, py = _parse_xy(nums[i], nums[i + 1])
                    pts.append([px, py])
                if len(pts) >= 2:
                    return ActionCommand(verb="stroke", args={"points": pts}, raw=line)
        if verb == "circle" and len(rest) >= 1:
            nums = [p for tok in rest for p in re.split(r"[,;]+", tok) if p.strip().strip("()[]")]
            if len(nums) >= 3:
                cx, cy = _parse_xy(nums[0], nums[1])
                r = max(2, min(2000, int(round(float(nums[2].strip("()[]"))))))
                segs = max(12, min(72, int(round(float(nums[3].strip("()[]")))))) if len(nums) >= 4 else 36
                return ActionCommand(verb="circle", args={"cx": cx, "cy": cy, "r": r, "segments": segs}, raw=line)
        if verb == "ellipse" and len(rest) >= 1:
            nums = [p for tok in rest for p in re.split(r"[,;]+", tok) if p.strip().strip("()[]")]
            if len(nums) >= 4:
                cx, cy = _parse_xy(nums[0], nums[1])
                rx = max(2, min(2000, int(round(float(nums[2].strip("()[]"))))))
                ry = max(2, min(2000, int(round(float(nums[3].strip("()[]"))))))
                angle = float(nums[4].strip("()[]")) if len(nums) >= 5 else 0.0
                segs = max(12, min(72, int(round(float(nums[5].strip("()[]")))))) if len(nums) >= 6 else 36
                return ActionCommand(
                    verb="ellipse",
                    args={"cx": cx, "cy": cy, "rx": rx, "ry": ry, "angle": angle, "segments": segs},
                    raw=line,
                )
        if verb in ("mouse_down", "mouse_up") and len(rest) >= 2:
            x, y = _parse_xy(rest[0], rest[1])
            return ActionCommand(verb=verb, args={"x": x, "y": y}, raw=line)
        if verb == "scroll" and len(rest) >= 4:
            x, y = _parse_xy(rest[0], rest[1])
            return ActionCommand(
                verb="scroll",
                args={
                    "x": x,
                    "y": y,
                    "dx": int(round(float(rest[2].strip("(),[]")))),
                    "dy": int(round(float(rest[3].strip("(),[]")))),
                },
                raw=line,
            )
        if verb in ("press", "hotkey") and len(rest) >= 1:
            keys = [k.strip().lower() for k in rest[0].split("+") if k.strip()]
            return ActionCommand(verb=verb, args={"keys": keys}, raw=line)
        if verb == "wait" and len(rest) >= 1:
            return ActionCommand(verb="wait", args={"ms": max(0, min(10_000, int(round(float(rest[0])))))}, raw=line)
        if verb == "noop":
            return ActionCommand(verb="noop", args={}, raw=line)
        if verb in ("escalate", "plan"):
            return ActionCommand(verb="escalate", args={"text": " ".join(rest).strip() or "hand off to slow planner"}, raw=line)
    except (ValueError, TypeError, OverflowError):
        return None
    return None


def _parse_dsml_block(verb: str, inner: str) -> ActionCommand | None:
    params = {}
    cursor = 0
    for match in _DSML_PARAM_RE.finditer(inner):
        key = match[2].lower()
        if inner[cursor:match.start()].strip() or key in params or not match[3].strip():
            return None
        params[key] = match[3]
        cursor = match.end()
    if inner[cursor:].strip():
        return None
    v = verb.lower()
    if v in ("type", "say", "open_app", "open_url", "done", "escalate"):
        keys = {
            "open_url": ("url", "text"),
            "open_app": ("app", "text", "name"),
        }.get(v, ("text", "message"))
        values = [params[k] for k in keys if k in params]
        if len(values) != 1 or len(params) != 1:
            return None
        # DSML values are already decoded. Re-parsing as quoted command text
        # would rewrite literal backslashes, curly quotes and whitespace.
        text = values[0] if v == "type" else values[0].strip()
        return ActionCommand(verb=v, args={"text": text}, raw=f"{v} {json.dumps(text, ensure_ascii=False)}")
    line = _dsml_block_to_line(v, {k: value.strip() for k, value in params.items()})
    return parse_action_line(line) if line else None


def _dsml_block_to_line(verb: str, params: dict[str, str]) -> str | None:
    v = verb.strip().lower()
    if v in ("click", "double_click", "right_click", "move") and "x" in params and "y" in params:
        return f"{v} {params['x']} {params['y']}"
    if v == "drag" and all(k in params for k in ("x1", "y1", "x2", "y2")):
        return f"drag {params['x1']} {params['y1']} {params['x2']} {params['y2']}"
    if v == "scroll" and "x" in params and "y" in params:
        return f"scroll {params['x']} {params['y']} {params.get('dx', '0')} {params.get('dy', '0')}"
    if v in ("press", "hotkey"):
        val = params.get("keys") or params.get("key")
        if val:
            return f"{v} {val}"
    if v == "wait":
        val = params.get("ms") or params.get("duration")
        return f"wait {val}" if val else None
    if v == "clear" and not params:
        return "clear"
    return None


class LineActionParser:
    def __init__(self) -> None:
        self._buf = ""
        self._verb: str | None = None
        self._body: list[str] = []
        self._in_parameter = False
        self._nested_verb: str | None = None
        self.invalid_blocks = 0
        self.invalid_lines = 0
        self.incomplete_blocks = 0

    def _discard_block(self) -> None:
        if self._verb:
            self.incomplete_blocks += 1
        self._verb = None
        self._in_parameter = False
        self._nested_verb = None
        self._body.clear()

    def _consume_line(self, line: str) -> list[ActionCommand]:
        s = line.strip()
        if not self._verb and (not _DSML_BOUNDARY_RE.match(s) or _DSML_INLINE_RE.fullmatch(s)):
            cmd = parse_action_line(line)
            if s and cmd is None:
                self.invalid_lines += 1
            return [cmd] if cmd is not None else []

        # Each boundary is consumed once. A fresh opener supersedes a broken
        # invocation so the next close can never execute the previous verb.
        out = []
        cursor = 0
        for boundary in _DSML_BOUNDARY_RE.finditer(line):
            if boundary["end_param"]:
                self._in_parameter = False
                self._nested_verb = None
                continue
            if self._in_parameter:
                # An invoke tag can be literal text. A second parameter opener
                # proves the previous parameter was truncated (no nesting).
                if boundary["verb"]:
                    self._nested_verb = boundary["verb"]
                elif boundary["param"]:
                    verb = self._nested_verb
                    self._discard_block()
                    self._verb = verb
                    self._in_parameter = bool(verb)
                    cursor = boundary.start()
                continue
            if boundary["verb"] or boundary["calls"]:
                self._discard_block()
                self._verb = boundary["verb"]
            elif boundary["param"]:
                self._in_parameter = bool(self._verb)
                continue
            elif self._verb:
                self._body.append(line[cursor:boundary.start()])
                command = _parse_dsml_block(self._verb, "".join(self._body))
                if command:
                    out.append(command)
                else:
                    self.invalid_blocks += 1
                self._verb = None
                self._body.clear()
            cursor = boundary.end()
        if self._verb:
            self._body.append(line[cursor:] + "\n")
        return out

    def feed(self, chunk: str) -> list[ActionCommand]:
        self._buf += chunk
        out: list[ActionCommand] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            out.extend(self._consume_line(line))
        return out

    def flush(self) -> list[ActionCommand]:
        out = self._consume_line(self._buf) if self._buf else []
        self._buf = ""
        self._discard_block()
        return out


_INSTANT_CLEAR_RE = re.compile(
    r"(?:请?(?:帮我)?(?:(?:清除|清空|清屏|擦掉|清掉|删掉)(?:一下)?(?:这朵花|这幅画|屏幕上的画|画笔|涂鸦|字幕|标注|画)|擦掉画)(?:一下)?"
    r"|(?:please\s+)?clear\s+(?:the\s+)?(?:ink|drawing|overlay|captions|flower))[\s。.!！]*",
    re.IGNORECASE,
)
_DESTRUCTIVE_PARTIAL_RE = re.compile(
    r"(?:删|清空|卸载|发送|发出|提交|付款|支付|关闭|退出|重启|关机|"
    r"\b(?:delete|remove|rm|send|submit|pay|purchase|close|quit|exit|kill|shutdown)\b)",
    re.IGNORECASE,
)
_OPEN_VERB_RE = re.compile(
    r"(?:打开|启动|切到|切换|进入|回到|进一下|开一下|\b(?:open|launch|start|go to|visit|switch to)\b)",
    re.IGNORECASE,
)
_INSTANT_SITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:bilibili|b站|哔哩哔哩|beli\s*beli)", re.IGNORECASE), "https://www.bilibili.com"),
    (re.compile(r"\bgithub\b", re.IGNORECASE), "https://github.com"),
    (re.compile(r"\barxiv\b", re.IGNORECASE), "https://arxiv.org"),
    (re.compile(r"(?:\byoutube\b|油管)", re.IGNORECASE), "https://www.youtube.com"),
    (re.compile(r"(?:\bgoogle\b|谷歌搜索)", re.IGNORECASE), "https://www.google.com"),
    (re.compile(r"(?:百度|\bbaidu\b)", re.IGNORECASE), "https://www.baidu.com"),
)
_INSTANT_APPS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?:vs\s*code|visual\s*studio\s*code)", re.IGNORECASE), "Visual Studio Code"),
    (re.compile(r"(?:谷歌浏览器|浏览器|\bchrome\b)", re.IGNORECASE), "Google Chrome"),
    (re.compile(r"\bsafari\b", re.IGNORECASE), "Safari"),
    (re.compile(r"(?:终端|\bterminal\b)", re.IGNORECASE), "Terminal"),
    (re.compile(r"(?:备忘录|\bnotes\b)", re.IGNORECASE), "Notes"),
    (re.compile(r"(?:计算器|\bcalculator\b)", re.IGNORECASE), "Calculator"),
    (re.compile(r"(?:微信|\bwechat\b)", re.IGNORECASE), "WeChat"),
    (re.compile(r"(?:飞书|\blark\b|\bfeishu\b)", re.IGNORECASE), "Lark"),
    (re.compile(r"(?:无边记|画板|白板|\bfreeform\b)", re.IGNORECASE), "Freeform"),
    (re.compile(r"(?:访达|\bfinder\b)", re.IGNORECASE), "Finder"),
    (re.compile(r"(?:系统设置|\bsettings\b)", re.IGNORECASE), "System Settings"),
    (re.compile(r"(?:邮件|\bmail\b)", re.IGNORECASE), "Mail"),
    (re.compile(r"(?:日历|\bcalendar\b)", re.IGNORECASE), "Calendar"),
)


def match_instant_clear(text: str) -> ActionCommand | None:
    """Match only a standalone request to clear the overlay, never a general erase request."""
    if _INSTANT_CLEAR_RE.fullmatch(text.strip()):
        return ActionCommand(verb="clear", args={}, raw="clear")
    return None


def match_instant_partial_prep(partial_text: str) -> ActionCommand | None:
    """Zero-LLM overlay clear or speculative reversible app/site open mid-sentence."""
    text = (partial_text or "").strip()
    if clear := match_instant_clear(text):
        return clear
    if not text or _DESTRUCTIVE_PARTIAL_RE.search(text):
        return None
    if not _OPEN_VERB_RE.search(text):
        return None
    for pat, url in _INSTANT_SITES:
        if pat.search(text):
            return ActionCommand(verb="open_url", args={"text": url}, raw=f'open_url "{url}"')
    for pat, app in _INSTANT_APPS:
        if pat.search(text):
            return ActionCommand(verb="open_app", args={"text": app}, raw=f'open_app "{app}"')
    return None
