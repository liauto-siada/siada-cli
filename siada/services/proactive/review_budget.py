"""Budget the daily review's first request without changing the persistence snapshot."""

import json
from collections.abc import Callable

from siada.services.proactive.journal_prompts import production_input, production_instructions, review_task
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.review_cli import CLI_BUDGET, clip, daily_memory, estimate, fit_items

SYSTEM = 24_000
NOTES = 16_000
ACTIONS = 6_000
PREVIOUS = 4_000
BACKGROUND = 10_000
PROFILE = 4_000
BUSINESS = NOTES + ACTIONS + PREVIOUS + BACKGROUND + PROFILE
FIRST_INPUT = SYSTEM + BUSINESS + CLI_BUDGET


def _size(value: object) -> int:
    return estimate(json.dumps(value, ensure_ascii=False))


def prepare_daily_context(task: dict, current: dict | None) -> dict:
    """Share the business allowance, protecting complete source records and completion facts."""
    reference = dict(task["reference"])
    storage = dict(task["storage"])
    if reference.get("memory"):
        reference["memory"] = daily_memory(reference["memory"])
    facts = _size(task["trigger_content"]) + _size(task["completed_actions"])
    # Notes and actions may borrow from any lower priority category.
    remaining = max(0, BUSINESS - facts)
    if current:
        content = clip(current["content"], min(PREVIOUS, remaining))
        task = {**task, "instructions": review_task(task["start_date"], {**current, "content": content})}
        remaining = max(0, remaining - _size(content))
    allowance = min(PROFILE, remaining)
    for key in ("summary", "profile"):
        if isinstance(reference.get(key), str):
            reference[key] = clip(reference[key], allowance)
            allowance = max(0, allowance - _size(reference[key]))
            remaining = max(0, remaining - _size(reference[key]))
    if "recent_background" in storage:
        background = dict(storage["recent_background"])
        room = min(BACKGROUND, remaining)
        entries = background.pop("entries", [])
        if _size(background) > room:
            background = {}
        room -= _size(background)
        selected = []
        for entry in entries:
            cost = _size(entry) + 2
            if cost <= room:
                selected.append(entry)
                room -= cost
        storage["recent_background"] = {**background, "entries": selected}
    return {**task, "storage": storage, "reference": reference}


def daily_request(task: dict, reference: dict, count: Callable[[str, str], int],
                  limit: int = FIRST_INPUT, count_material: Callable[[str], int] = estimate) -> tuple[str, str]:
    """Recount rendered instructions, tool schemas and input after each reduction."""
    storage = dict(task["storage"])
    reference = dict(reference)
    task = dict(task)
    activity = task.get("cli_activity", {})
    sessions = activity.get("sessions", [])
    events = activity.get("events", [])

    def reduced(budget: int) -> dict:
        share = budget * len(sessions) // max(1, len(sessions) + len(events))
        excerpts = fit_items(sessions, share, 16_000)
        summaries = fit_items(events, budget - sum(map(estimate, excerpts)), 4_000)
        if not excerpts and not summaries:
            return {}
        return {"sessions": excerpts, "events": summaries}

    budget = min(CLI_BUDGET, _size(activity))
    while activity:
        cost = count_material(json.dumps([reference.get("memory"), task["cli_activity"]], ensure_ascii=False))
        if cost <= CLI_BUDGET:
            break
        budget = budget * CLI_BUDGET // cost * 95 // 100
        smaller = reduced(budget)
        if not smaller:
            raise ProactiveError("review_input_too_large", "日报会话材料超过模型输入预算。", 422)
        task["cli_activity"] = smaller

    def rendered() -> tuple[str, str, int]:
        instructions = production_instructions(storage, reference)
        message = production_input(task)
        return instructions, message, count(instructions, message)

    instructions, message, total = rendered()
    if total <= limit:
        return instructions, message
    for group, keys in ((storage, ("recent_background",)), (reference, ("summary", "profile", "memory"))):
        for key in keys:
            group.pop(key, None)
        instructions, message, total = rendered()
        if total <= limit:
            return instructions, message

    # Preserve a share of every conversation, including CLI-only evidence.
    while activity and budget > 32:
        budget = min(budget * 3 // 4, max(32, budget - (total - limit)))
        smaller = reduced(budget)
        if not smaller:
            break
        task["cli_activity"] = smaller
        instructions, message, total = rendered()
        if total <= limit:
            return instructions, message
    if task["trigger_content"]["content"] and activity:
        task.pop("cli_activity")
        instructions, message, total = rendered()
        if total <= limit:
            return instructions, message
    raise ProactiveError("review_input_too_large", "日报必需材料超过模型输入预算，请缩小记录范围。", 422)