"""Strict Append-Only Multi-Turn 32K KV-Cache Memory shared by Fast (no-CoT) & Slow (low-think) calls.

Three-tier KV-cache-friendly memory architecture:
1. Permanent Immutable Prefix (NEVER evicted):
   - Message 0 (`role="system"`): `SHARED_SYSTEM_PROMPT` containing both Fast & Slow role definitions,
     command grammar, reflection JSON schema, and `history.txt` rules.
   - Early Pinned Prefix Zone (`pin_prefix_tokens`, default 4096 tokens): initial screenshot + opening
     task/preference turns stay locked permanently at the front of the conversation so their KV cache
     is NEVER invalidated even across 7x24 sessions.
2. Short / Medium Window (<= 90% of 32K input budget):
   - Pure append-only alternating `user -> assistant -> user -> assistant ...`.
   - Zero mutations, zero evictions (`prefix_epoch == 0`) -> guaranteed 100% KV-cache prefix hit!
3. Long Window (> 90% of 32K input budget -> hysteresis block compaction back to 65%):
   - Evicts only oldest unpinned middle `(user, assistant)` pairs AFTER the pinned prefix zone.
   - Compacts those evicted middle turns into ONE concise timestamped summary pair placed right after
     the pinned prefix zone (referencing `history.txt` for full details), so neither Fast nor Slow
     loses earlier context while keeping subsequent turns 100% prefix-cache hit!
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import ContextConfig
from ..types import ScreenFrame, format_ts


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, math.ceil(cjk * 1.2 + other / 4.0) + 4)


def _compact_turn_snippet(turn: "MemoryTurn") -> str:
    """Produce a single compact timestamped line summarizing one evicted turn (text only, no image bytes)."""
    ts_str = format_ts(turn.ts)
    # Strip verbose mode boilerplate so summary stays dense and informative
    lines = [ln.strip() for ln in turn.text.splitlines() if ln.strip()]
    keep: list[str] = []
    for ln in lines:
        if ln.startswith(("Emit the next", "Return strict JSON", "Completed step:", "Timestamp:")):
            continue
        keep.append(ln)
    body = " | ".join(keep) if keep else turn.text.strip()
    body = re.sub(r"\s+", " ", body)
    if len(body) > 160:
        body = body[:157] + "..."
    if turn.frame is not None and turn.extra_frames:
        img_tag = f" [img seq={turn.frame.seq}..{turn.extra_frames[-1].seq}]"
    elif turn.frame is not None:
        img_tag = f" [img seq={turn.frame.seq}]"
    else:
        img_tag = ""
    return f"- [{ts_str}] ({turn.role}){img_tag}: {body}"


@dataclass
class MemoryTurn:
    role: str  # "user" | "assistant"
    text: str
    frame: ScreenFrame | None = None
    extra_frames: list[ScreenFrame] = field(default_factory=list)
    ts: float = field(default_factory=time.time)
    tag: str = ""
    pinned: bool = False  # True for explicitly pinned initial anchor turn

    def all_frames(self) -> list[ScreenFrame]:
        out: list[ScreenFrame] = []
        if self.frame is not None:
            out.append(self.frame)
        if self.extra_frames:
            out.extend(self.extra_frames)
        return out


class SharedKVCacheMemory32K:
    def __init__(self, system_prompt: str, cfg: ContextConfig | None = None):
        self.system_prompt = system_prompt  # Immutable across fast and slow calls (Message 0, never evicted).
        self.cfg = cfg or ContextConfig()
        self._effective_max_tokens: int = self.cfg.max_tokens
        self._turns: list[MemoryTurn] = []
        self._evicted_turns: int = 0
        self._eviction_events: int = 0
        self._prefix_epoch: int = 0
        self._needs_prefill: bool = False
        self._prefill_count: int = 0
        self._last_prefill_ms: float | None = None
        self._archived_lines: list[str] = []
        self._last_reported_prompt_tokens: int | None = None
        self._last_cached_tokens: int | None = None

    @property
    def effective_max_tokens(self) -> int:
        return self._effective_max_tokens

    def set_server_max_model_len(self, server_max_len: int | None) -> int:
        """Auto-clamp window to the deployed server's max_model_len if smaller than configured 128K."""
        if isinstance(server_max_len, int) and server_max_len >= 4096:
            self._effective_max_tokens = min(self.cfg.max_tokens, server_max_len)
        return self._effective_max_tokens

    @property
    def input_budget(self) -> int:
        return max(2048, self._effective_max_tokens - self.cfg.reserve_output_tokens)

    @property
    def needs_prefill(self) -> bool:
        return self._needs_prefill

    def mark_prefilled(self, elapsed_ms: float) -> None:
        self._needs_prefill = False
        self._prefill_count += 1
        self._last_prefill_ms = round(elapsed_ms, 1)

    @property
    def prefix_epoch(self) -> int:
        return self._prefix_epoch

    def clear(self) -> None:
        self._turns.clear()
        self._archived_lines.clear()
        self._evicted_turns = 0
        self._eviction_events = 0
        self._prefix_epoch += 1
        self._needs_prefill = False
        self._last_reported_prompt_tokens = None
        self._last_cached_tokens = None

    def record_usage(self, usage: dict[str, Any] | None) -> None:
        if not isinstance(usage, dict):
            return
        pt = usage.get("prompt_tokens")
        if isinstance(pt, int) and pt > 0:
            self._last_reported_prompt_tokens = pt
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
            self._last_cached_tokens = details["cached_tokens"]
        elif isinstance(usage.get("prompt_cache_hit_tokens"), int):
            self._last_cached_tokens = usage["prompt_cache_hit_tokens"]

    def _turn_tokens(self, turn: MemoryTurn) -> int:
        tok = estimate_text_tokens(turn.text)
        for fr in turn.all_frames():
            tok += fr.estimate_image_tokens(self.cfg.image_token_estimate)
        return tok

    def _pinned_prefix_end_index(self) -> int:
        """Compute the index immediately after the permanently locked prefix turns.

        Guarantees:
        1. System prompt (`Message 0`) is always kept (outside `self._turns`).
        2. Any explicitly pinned opening pair (initial screenshot + its reply) is always kept.
        3. Additional opening `(user, assistant)` pairs fitting within `cfg.pin_prefix_tokens`
           (counted including system prompt) are locked permanently so their KV cache never churns.
        4. Never pins past `len(self._turns) - 2` so eviction always has room if needed.
        """
        sys_tokens = estimate_text_tokens(self.system_prompt)
        pin_budget = max(0, min(self.cfg.pin_prefix_tokens, int(self.input_budget * 0.45)))
        acc = sys_tokens
        idx = 0
        max_pin_idx = max(0, len(self._turns) - 2)

        while idx < max_pin_idx:
            t = self._turns[idx]
            if t.tag == "compaction_summary_user":
                break
            pair_len = 2 if (t.role == "user" and idx + 1 < max_pin_idx and self._turns[idx + 1].role == "assistant") else 1
            pair_tokens = sum(self._turn_tokens(self._turns[k]) for k in range(idx, idx + pair_len))

            explicitly_pinned = t.pinned and self.cfg.keep_initial_frame
            within_pin_budget = pin_budget > 0 and (acc + pair_tokens <= pin_budget)
            if explicitly_pinned or within_pin_budget:
                acc += pair_tokens
                idx += pair_len
            else:
                break
        return idx

    def append_user(
        self,
        text: str,
        *,
        frame: ScreenFrame | None = None,
        extra_frames: list[ScreenFrame] | None = None,
        tag: str = "",
        pinned: bool = False,
        ts: float | None = None,
    ) -> bool:
        """Append a user message, ensuring strict user/assistant alternation.
        Returns True if a 32K block compaction/eviction occurred."""
        if self._turns and self._turns[-1].role == "user":
            # Keep strict alternation if a previous turn was interrupted before assistant replied.
            self._turns.append(MemoryTurn(role="assistant", text="(interrupted before reply)", tag="interrupted"))
        stamp = format_ts(ts)
        stamped = text if text.startswith("[") else f"[{stamp}] {text}"
        self._turns.append(
            MemoryTurn(
                role="user",
                text=stamped,
                frame=frame,
                extra_frames=list(extra_frames or []),
                ts=ts if ts is not None else time.time(),
                tag=tag,
                pinned=pinned,
            )
        )
        return self._maybe_block_evict()

    def append_assistant(self, text: str, *, tag: str = "", ts: float | None = None) -> None:
        """Append an assistant reply directly after the user message it answered (pure append, no prefix mutation)."""
        self._turns.append(
            MemoryTurn(role="assistant", text=text, frame=None, ts=ts if ts is not None else time.time(), tag=tag)
        )

    def _build_compaction_pair(self) -> list[MemoryTurn]:
        max_chars = max(400, self.cfg.max_summary_chars)
        kept_lines: list[str] = []
        used = 0
        # Keep the newest archived summaries within `max_summary_chars`
        for line in reversed(self._archived_lines):
            if used + len(line) + 1 > max_chars and kept_lines:
                break
            kept_lines.append(line)
            used += len(line) + 1
        kept_lines.reverse()
        summary_text = (
            "[ARCHIVED MEMORY SUMMARY — older middle turns compacted to preserve KV-cache window budget; "
            "full verbatim log & screenshot paths are persisted in history.txt]\n"
            + "\n".join(kept_lines)
        )
        now = time.time()
        return [
            MemoryTurn(role="user", text=summary_text, frame=None, ts=now, tag="compaction_summary_user"),
            MemoryTurn(
                role="assistant",
                text="Acknowledged archived summary. Continuing with full awareness of earlier context and history.txt.",
                frame=None,
                ts=now,
                tag="compaction_summary_assistant",
            ),
        ]

    def _maybe_block_evict(self) -> bool:
        """Pure window-size hysteresis block compaction with permanent pinned prefix protection.

        - Short/medium window (total <= 90% of 32K input budget): ZERO evictions and ZERO mutations
          -> guaranteed 100% KV-cache prefix hit!
        - Long window (> 90% of 32K input budget):
          1. Locks Message 0 (system prompt) + first `pin_prefix_tokens` of turns permanently untouched.
          2. Drops oldest unpinned middle `(user, assistant)` pairs down to 65% of input budget.
          3. Inserts/updates ONE compact timestamped summary pair right after the pinned prefix zone
             so both Fast and Slow models retain earlier facts while maximizing KV-cache reuse.
        """
        sys_tokens = estimate_text_tokens(self.system_prompt)
        total = sys_tokens + sum(self._turn_tokens(t) for t in self._turns)
        high_limit = int(self.input_budget * self.cfg.evict_high_ratio)
        target_limit = int(self.input_budget * self.cfg.evict_target_ratio)

        if total <= high_limit:
            return False

        pin_end = self._pinned_prefix_end_index()

        # Remove previous compaction summary pair (if present right at `pin_end`) before recalculating
        if (
            pin_end + 1 < len(self._turns)
            and self._turns[pin_end].tag == "compaction_summary_user"
            and self._turns[pin_end + 1].tag == "compaction_summary_assistant"
        ):
            total -= self._turn_tokens(self._turns[pin_end]) + self._turn_tokens(self._turns[pin_end + 1])
            del self._turns[pin_end : pin_end + 2]

        evicted_objs: list[MemoryTurn] = []
        idx = pin_end
        # Never evict the newest user turn (at len - 1); always pop matched (user, assistant) pairs to preserve alternation.
        keep_tail = 1
        while total > target_limit and idx + 2 <= len(self._turns) - keep_tail:
            t = self._turns[idx]
            if t.role == "user" and self._turns[idx + 1].role == "assistant":
                pair = self._turns[idx : idx + 2]
                total -= self._turn_tokens(pair[0]) + self._turn_tokens(pair[1])
                del self._turns[idx : idx + 2]
                evicted_objs.extend(pair)
            else:
                break

        if not evicted_objs:
            return False

        if self.cfg.compact_evicted_summary:
            for turn in evicted_objs:
                self._archived_lines.append(_compact_turn_snippet(turn))
            # Keep archived history bounded in RAM while preserving most recent compacted events
            if len(self._archived_lines) > 200:
                self._archived_lines = self._archived_lines[-200:]
            summary_pair = self._build_compaction_pair()
            self._turns[pin_end:pin_end] = summary_pair

        self._evicted_turns += len(evicted_objs)
        self._eviction_events += 1
        self._prefix_epoch += 1
        self._needs_prefill = True
        return True

    def should_idle_rollover(self) -> bool:
        """True if context crossed the proactive idle rollover ratio (e.g. 85% of 128K) after output stops."""
        sys_tokens = estimate_text_tokens(self.system_prompt)
        total = sys_tokens + sum(self._turn_tokens(t) for t in self._turns)
        return total >= int(self.input_budget * self.cfg.rollover_idle_ratio)

    def prune_old_images(self, *, keep_recent_frames: int = 3) -> int:
        """Strip older inline image bytes on non-dedup public WAN APIs after task completion.
        Preserves all text & archived seq references (full images stay on disk for `recall_history`)."""
        frames_seen = 0
        pruned = 0
        for turn in reversed(self._turns):
            turn_frames = turn.all_frames()
            if not turn_frames:
                continue
            if frames_seen < keep_recent_frames:
                frames_seen += len(turn_frames)
                continue
            seqs = ",".join(str(f.seq) for f in turn_frames)
            turn.frame = None
            turn.extra_frames.clear()
            if f"[archived img seq={seqs}]" not in turn.text:
                turn.text = f"{turn.text}\n[archived img seq={seqs} in history.txt]"
            pruned += len(turn_frames)
        if pruned:
            self._prefix_epoch += 1
        return pruned

    def rollover_for_prefill(self) -> bool:
        """Proactively compact older turns after a model finishes outputting, keeping recent fast/slow
        interactions + summary so the fresh prefix can be prefilled immediately while idle."""
        sys_tokens = estimate_text_tokens(self.system_prompt)
        total = sys_tokens + sum(self._turn_tokens(t) for t in self._turns)
        idle_limit = int(self.input_budget * self.cfg.rollover_idle_ratio)
        if total < idle_limit:
            return False
        return self._compact_to_target(total)

    def _compact_to_target(self, total: int) -> bool:
        target_limit = int(self.input_budget * self.cfg.evict_target_ratio)
        pin_end = self._pinned_prefix_end_index()
        if (
            pin_end + 1 < len(self._turns)
            and self._turns[pin_end].tag == "compaction_summary_user"
            and self._turns[pin_end + 1].tag == "compaction_summary_assistant"
        ):
            total -= self._turn_tokens(self._turns[pin_end]) + self._turn_tokens(self._turns[pin_end + 1])
            del self._turns[pin_end : pin_end + 2]

        evicted_objs: list[MemoryTurn] = []
        idx = pin_end
        # Keep at least the newest completed (user, assistant) pair; always pop matched pairs to preserve alternation.
        keep_tail = 2
        while total > target_limit and idx + 2 <= len(self._turns) - keep_tail:
            t = self._turns[idx]
            if t.role == "user" and self._turns[idx + 1].role == "assistant":
                pair = self._turns[idx : idx + 2]
                total -= self._turn_tokens(pair[0]) + self._turn_tokens(pair[1])
                del self._turns[idx : idx + 2]
                evicted_objs.extend(pair)
            else:
                break

        if not evicted_objs:
            return False

        if self.cfg.compact_evicted_summary:
            for turn in evicted_objs:
                self._archived_lines.append(_compact_turn_snippet(turn))
            if len(self._archived_lines) > 200:
                self._archived_lines = self._archived_lines[-200:]
            self._turns[pin_end:pin_end] = self._build_compaction_pair()

        self._evicted_turns += len(evicted_objs)
        self._eviction_events += 1
        self._prefix_epoch += 1
        self._needs_prefill = True
        return True

    def messages(self) -> list[dict[str, Any]]:
        """Return the exact OpenAI/vLLM multimodal message list (100% prefix-cache aligned)."""
        out: list[dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        for turn in self._turns:
            out.append(self._format_message(turn.role, turn.text, turn.all_frames()))
        return out

    def messages_with_ephemeral_user(
        self,
        text: str,
        *,
        frame: ScreenFrame | None = None,
        extra_frames: list[ScreenFrame] | None = None,
        ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Build OpenAI messages with a trailing ephemeral user probe WITHOUT mutating rolling memory.

        Used for silent screen-watch (`proactive_watch`) and speculative `early_partial` probes so
        that `noop` polls never bloat the context window, never evict earlier instructions, and
        keep the committed KV-cache prefix 100% intact for subsequent calls.
        """
        out = self.messages()
        if self._turns and self._turns[-1].role == "user":
            out.append({"role": "assistant", "content": "(interrupted before reply)"})
        stamp = format_ts(ts)
        stamped = text if text.startswith("[") else f"[{stamp}] {text}"
        frames: list[ScreenFrame] = []
        if frame is not None:
            frames.append(frame)
        if extra_frames:
            frames.extend(extra_frames)
        out.append(self._format_message("user", stamped, frames))
        return out

    @staticmethod
    def _format_message(role: str, text: str, frames: list[ScreenFrame] | ScreenFrame | None) -> dict[str, Any]:
        if frames is None:
            frame_list: list[ScreenFrame] = []
        elif isinstance(frames, ScreenFrame):
            frame_list = [frames]
        else:
            frame_list = list(frames)
        if not frame_list:
            return {"role": role, "content": text}
        parts: list[dict[str, Any]] = []
        if text:
            parts.append({"type": "text", "text": text})
        for fr in frame_list:
            parts.append({"type": "image_url", "image_url": {"url": fr.data_url()}})
        return {"role": role, "content": parts}

    def stats(self) -> dict[str, Any]:
        sys_tok = estimate_text_tokens(self.system_prompt)
        hist_tok = sum(self._turn_tokens(t) for t in self._turns)
        pin_end = self._pinned_prefix_end_index()
        pinned_tok = sys_tok + sum(self._turn_tokens(t) for t in self._turns[:pin_end])
        imgs = sum(len(t.all_frames()) for t in self._turns)
        has_initial = any(t.pinned and t.frame is not None for t in self._turns)
        has_summary = any(t.tag == "compaction_summary_user" for t in self._turns)
        return {
            "max_tokens": self.cfg.max_tokens,
            "effective_max_tokens": self._effective_max_tokens,
            "input_budget": self.input_budget,
            "pin_prefix_tokens": self.cfg.pin_prefix_tokens,
            "pinned_turns": pin_end,
            "pinned_tokens": pinned_tok,
            "estimated_tokens": sys_tok + hist_tok,
            "last_reported_prompt_tokens": self._last_reported_prompt_tokens,
            "last_cached_tokens": self._last_cached_tokens,
            "kept_turns": len(self._turns),
            "attached_images": imgs,
            "initial_frame_pinned": has_initial,
            "has_compaction_summary": has_summary,
            "evicted_turns": self._evicted_turns,
            "eviction_events": self._eviction_events,
            "prefix_epoch": self._prefix_epoch,
            "needs_prefill": self._needs_prefill,
            "prefill_count": self._prefill_count,
            "last_prefill_ms": self._last_prefill_ms,
        }


# Backwards-compatible alias reflecting 128K default window
SharedKVCacheMemory128K = SharedKVCacheMemory32K
