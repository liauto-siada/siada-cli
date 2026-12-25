"""Read bounded, date-specific evidence from local main-agent histories."""

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from siada.config.conf_store import get_conf_section
from siada.services.session_jsonl import HISTORY_JSONL
from siada.support.message_classifier import first_session_user_text

BEIJING = ZoneInfo("Asia/Shanghai")
EVENT_BUDGET = 32_000
SESSION_BUDGET = 56_000
MEMORY_BUDGET = 4_000
CLI_BUDGET = EVENT_BUDGET + SESSION_BUDGET + 2 * MEMORY_BUDGET
SESSION = re.compile(r"\d{13}-[0-9a-f]{8}")
SENSITIVE = re.compile(
    r"(?i)password|passwd|secret|token|api[_ -]?key|authorization|bearer\s|cookie|private key|"
    r"密码|密钥|口令|sk-[\w-]{10,}|[a-z0-9_+/=-]{40,}|https?://|/Users/|/home/"
)


def estimate(text: str) -> int:
    # Preview must stay offline even on machines without tokenizer assets.
    # Allow one token per three ASCII bytes or one typical CJK character.
    return (len(text.encode("utf-8", errors="replace")) + 2) // 3


def clip(text: str, limit: int) -> str:
    if estimate(text) <= limit:
        return text
    if limit < 8:
        return ""
    data = text.encode("utf-8", errors="replace")
    size = (limit - 3) * 3
    # Keep the original intent and the latest outcome, with an explicit gap.
    return data[:size // 3].decode(errors="ignore") + " […] " + data[-(size * 2 // 3):].decode(errors="ignore")


def _clean(text: str, limit: int) -> str:
    text = re.sub(r"```.*?(?:```|\Z)", "", text, flags=re.S)
    lines = (line.strip() for line in text.splitlines()
             if not SENSITIVE.search(line) and not line.startswith(("    ", "$ ", "diff ", "@@")))
    return clip(" ".join(lines).strip(), limit)


def fit_items(items: list[str], budget: int, per_item: int) -> list[str]:
    # Share capacity across sources before lending unused space to longer ones.
    items = list(dict.fromkeys(filter(None, items)))
    sizes = [estimate(item) for item in items]
    allocated = [0] * len(items)
    for cap in (min(256, per_item), per_item, budget):
        pending = [i for i, size in enumerate(sizes) if allocated[i] < min(size, cap)]
        while pending and budget:
            share = max(1, budget // len(pending))
            for i in pending:
                delta = min(share, budget, min(sizes[i], cap) - allocated[i])
                allocated[i] += delta
                budget -= delta
            pending = [i for i in pending if allocated[i] < min(sizes[i], cap)]
    return [part for item, size in zip(items, allocated) if (part := _excerpt(item, size))]


def _excerpt(text: str, size: int) -> str:
    """Spend scarce session space on intent, corrections and the last result."""
    if estimate(text) <= size or "\n" not in text or size < 128:
        return clip(text, size)
    turns = text.splitlines()
    corrections = [turn for turn in turns[1:-1] if re.search(
        r"更正|改为|纠正|最终|确认|已提交|测试通过|验证通过|correction|verified|committed", turn, re.I
    )]
    if not corrections:
        return clip(text, size)
    first = clip(turns[0], size // 4)
    last = clip(turns[-1], size // 2)
    remaining = size - estimate(first) - estimate(last) - 8
    middle = clip("\n".join(corrections), remaining)
    return "\n[…]\n".join([first, middle, last])


def daily_memory(memory: dict) -> dict:
    return {key: fit_items([_clean(value, MEMORY_BUDGET) for value in values if isinstance(value, str)],
                           MEMORY_BUDGET, MEMORY_BUDGET)
            for key, values in memory.items() if key in {"memory", "user"} and isinstance(values, list)}


def _session(path: Path, day: str) -> tuple[str, bool]:
    turns = []
    single_day = True
    active = False
    with path.open("rb") as stream:
        while line := stream.readline(256_001):
            if len(line) > 256_000:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(256_001)
                single_day = active = False
                continue
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or row.get("type") != "message":
                    continue
                item = row.get("payload")
                if not isinstance(item, dict) or item.get("_injected") or item.get("_source_session_id"):
                    continue
                stamp = datetime.fromisoformat(str(row.get("timestamp")))
                if not stamp.tzinfo or stamp.astimezone(BEIJING).date().isoformat() != day:
                    single_day = active = False
                    continue
            except (ValueError, OverflowError, RecursionError):
                single_day = active = False
                continue
            if item.get("role") == "user":
                prompt = first_session_user_text([item])
                if "<user_input>" not in prompt or "</user_input>" not in prompt:
                    continue
                prompt = prompt.partition("<user_input>")[2].partition("</user_input>")[0]
                prompt = _clean(prompt, 2_000)
                active = bool(prompt and not prompt.startswith(("# Journal task", "/"))
                              and prompt.lower() not in {"你好", "谢谢", "hi", "hello", "好的", "ok"})
                if active:
                    turns.append([stamp.astimezone(BEIJING).strftime("%H:%M:%S"), prompt, ""])
            elif active and item.get("role") == "assistant" and item.get("phase") != "commentary":
                content = item.get("content")
                if isinstance(content, list):
                    content = " ".join(p["text"] for p in content if isinstance(p, dict)
                                       and p.get("type") in {"text", "output_text"}
                                       and isinstance(p.get("text"), str))
                if isinstance(content, str):
                    turns[-1][2] = _clean(content, 4_000)
    return "\n".join(f"{time} 请求 {q}  回复 {a}" for time, q, a in turns), single_day


def _event(path: Path, memory: Path) -> tuple[str, str]:
    with path.open(encoding="utf-8") as stream:
        text = stream.read(32768)
    sources = re.findall(r"session/([\w.-]+\.md)", text)
    if len(sources) != 1:
        return "", ""
    source = memory / "session" / sources[0]
    if source.is_symlink() or source.parent.is_symlink():
        return "", ""
    with source.open(encoding="utf-8") as stream:
        match = re.search(r"\*\*Session ID\*\*:\s*([\w-]+)", stream.read(2048))
    return (match[1], _clean(text.split("## Source Session")[0], 4_000)) if match else ("", "")


def cli_evidence(home: Path, day: str) -> dict:
    if get_conf_section("memory").get("enabled", True) is False:
        return {}
    start = datetime.fromisoformat(day).replace(tzinfo=BEIJING).timestamp()
    sessions = {}
    eligible = set()
    root = home / "data" / "tmp"
    for path in sorted(root.glob(f"*/sessions/*/{HISTORY_JSONL}"), reverse=True):
        sid = path.parent.name
        try:
            if (not SESSION.fullmatch(sid) or path.stat().st_mtime < start
                    or int(sid[:13]) >= (start + 86400) * 1000
                    or path.resolve() != path or not path.is_file()):
                continue
            excerpt, single_day = _session(path, day)
        except (OSError, RuntimeError, UnicodeError):
            continue
        if excerpt:
            sessions[sid] = excerpt
            if single_day:
                eligible.add(sid)
    events = {}
    memory = home / "workspace" / "memory"
    for path in sorted((memory / "events").glob(f"{day}-*.md"), reverse=True):
        try:
            if not eligible or path.resolve() != path or not path.is_file():
                continue
            sid, text = _event(path, memory)
            if sid in eligible and text:
                events.setdefault(sid, text)
        except (OSError, RuntimeError, UnicodeError):
            continue
    summaries = list(dict.fromkeys(events.values()))
    conversations = []
    for sid, text in sorted(sessions.items()):
        summary = events.get(sid, "")
        # Keep corrections and replies even when a derived event exists.
        if summary:
            text = "\n".join(line for line in text.splitlines()
                             if any(part.strip() and part.strip() not in summary
                                    for part in line.partition(" 请求 ")[2].partition("  回复 ")[::2]))
        if text:
            conversations.append(text)
    available = EVENT_BUDGET + SESSION_BUDGET
    event_limit = max(EVENT_BUDGET, available - sum(map(estimate, conversations)))
    chosen = fit_items(summaries, event_limit, 4_000)
    excerpts = fit_items(sorted(conversations), available - sum(map(estimate, chosen)), 16_000)
    return {"events": chosen, "sessions": excerpts} if chosen or excerpts else {}