"""Read the last voice traces without displaying ordinary brain.log content."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable


DEFAULT_LOG = Path.home() / "Library/Logs/Skydive-Agent/brain.log"
PREFIX = "[VOICE_TIMING] "


def traces(lines: Iterable[str]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for line in lines:
        if not line.startswith(PREFIX):
            continue
        try:
            event = json.loads(line[len(PREFIX):])
        except ValueError:
            continue
        if not isinstance(event, dict) or not isinstance(event.get("trace_id"), str):
            continue
        if not re.fullmatch("[0-9a-f]{32}", event["trace_id"]) or not isinstance(event.get("unix_ms"), int):
            continue
        if not isinstance(event.get("offset_ms"), (float, int)) or not isinstance(event.get("stage"), str):
            continue
        groups.setdefault(event["trace_id"], []).append(event)
    return groups


def summary(events: list[dict]) -> list[str]:
    # Do not sum nested spans. An early command may even precede VAD end.
    def first(stage: str, *, include_early: bool = False) -> dict:
        return next((e for e in events if e["stage"] == stage and (include_early or not e.get("early"))), {})

    start = events[0]
    end = first("vad_end") or first("ptt_end")
    asr = first("asr_result")
    action = first("action_start")
    task = first("task_end")
    outcome = "done" if task.get("completed") else "incomplete"
    if asr.get("accepted") is False:
        outcome = "ignored"
    elif first("task_cancelled") or first("batch_cancelled") or first("stream_cancelled"):
        outcome = "cancelled"
    elif first("batch_error") or first("stream_error") or first("task_error"):
        outcome = "error"
    route = start.get("engine", "-")
    source = first("cli_asr").get("session_source")
    if source:
        route += "/" + source
    columns = [
        end.get("audio_ms"), end.get("silence_ms"), asr.get("after_end_ms"),
        first("task_submit").get("prepare_ms"), first("initial_frame").get("elapsed_ms"),
        first("fast_first_text").get("ttft_ms"), action.get("after_end_ms"),
        first("action_end").get("after_end_ms"), task.get("after_end_ms"),
    ]
    stamp = datetime.fromtimestamp(start["unix_ms"] / 1000).strftime("%m-%d %H:%M:%S")
    return [stamp, start["trace_id"][:10], route,
            *["-" if v is None else f"{v:.1f}" for v in columns],
            "yes" if first("action_start", include_early=True).get("early") else "-", outcome]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", nargs="?", default=str(DEFAULT_LOG), help="brain.log path or - for stdin")
    parser.add_argument("-n", type=int, default=10, help="Number of recent utterances")
    parser.add_argument("--detail", nargs="?", const="", help="Show latest timeline or select a trace ID prefix")
    args = parser.parse_args()
    if args.log == "-":
        groups = traces(sys.stdin)
    else:
        try:
            with Path(args.log).open(encoding="utf-8", errors="replace") as stream:
                groups = traces(stream)
        except OSError as exc:
            parser.error(str(exc))
    if not groups:
        print("No [VOICE_TIMING] entries. Record a new utterance with the updated voice backend.")
        return
    if args.detail is not None:
        matches = [key for key in groups if key.startswith(args.detail)]
        if not matches or (args.detail and len(matches) > 1):
            parser.error("Trace ID prefix must match one utterance")
        print("trace_id", matches[-1])
        for row in groups[matches[-1]]:
            fields = " ".join(f"{k}={v}" for k, v in row.items()
                              if k not in {"trace_id", "stage", "early", "unix_ms", "offset_ms"})
            print(f"{row['offset_ms']:9.2f} ms  {'early' if row.get('early') else '     '}  {row['stage']:<23} {fields}")
        return
    print("All times in ms. + columns are measured from VAD end or push-to-talk release.")
    rows = [["Time", "Trace", "ASR", "Audio", "Silence", "+Text", "Prep", "Frame",
             "TTFT", "+Action", "+Result", "+End", "Early", "Status"]]
    rows.extend(summary(group) for group in list(groups.values())[-max(1, args.n):])
    widths = [max(map(len, values)) for values in zip(*rows)]
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


if __name__ == "__main__":
    main()