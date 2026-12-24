"""Normalize unambiguous string nulls before FunctionTool validation."""

from __future__ import annotations

import copy
import json
from functools import wraps
from typing import Any

from agents import Agent, FunctionTool


# String fields need explicit opt-in: "null" can be valid text or a filename.
_NULL_STRING_FIELDS = {
    "run_cmd": frozenset({"cwd"}),
    "fact_store": frozenset({"category"}),
}


def is_null_placeholder(value: Any) -> bool:
    """Recognize empty and stringified null values, with one layer of quotes."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text.casefold() in {"", "null", "none"}


def _branches(schema: dict, root: dict) -> list[dict]:
    ref = schema.get("$ref", "")
    if ref.startswith("#/$defs/"):
        schema = root.get("$defs", {}).get(ref[len("#/$defs/"):], {})
    if "anyOf" in schema:
        return [
            branch
            for option in schema["anyOf"]
            for branch in _branches(option, root)
        ]
    return [schema]


def _normalize(value: Any, schema: dict, root: dict, *, allow_string: bool = False) -> Any:
    branches = _branches(schema, root)
    types = {
        kind
        for branch in branches
        for kind in (
            branch.get("type", [])
            if isinstance(branch.get("type"), list)
            else [branch.get("type")]
        )
    }
    if (
        "null" in types
        and ("string" not in types or allow_string)
        and None not in types
        and is_null_placeholder(value)
    ):
        return None
    if isinstance(value, dict):
        objects = [branch for branch in branches if branch.get("type") == "object"]
        if len(objects) == 1:
            properties = objects[0].get("properties", {})
            return {
                key: _normalize(item, properties[key], root) if key in properties else item
                for key, item in value.items()
            }
    if isinstance(value, list):
        arrays = [branch for branch in branches if branch.get("type") == "array"]
        if len(arrays) == 1 and "items" in arrays[0]:
            return [_normalize(item, arrays[0]["items"], root) for item in value]
    return value


def normalize_tool_arguments(tool: FunctionTool, arguments: str) -> str:
    """Leave malformed JSON and ambiguous text to the tool's existing policy."""
    try:
        parsed = json.loads(arguments)
    except (ValueError, TypeError):
        return arguments
    if not isinstance(parsed, dict):
        return arguments
    schema = tool.params_json_schema
    properties = schema.get("properties", {})
    string_fields = _NULL_STRING_FIELDS.get(tool.name, frozenset())
    normalized = {
        key: _normalize(value, properties[key], schema, allow_string=key in string_fields)
        if key in properties else value
        for key, value in parsed.items()
    }
    if normalized == parsed:
        return arguments
    return json.dumps(normalized, ensure_ascii=False)


def _can_normalize(
    schema: dict, root: dict, *, allow_string: bool = False, seen: frozenset[int] = frozenset()
) -> bool:
    if id(schema) in seen:
        return False
    seen = seen | {id(schema)}
    if _normalize("null", schema, root, allow_string=allow_string) is None:
        return True
    for branch in _branches(schema, root):
        children = list(branch.get("properties", {}).values())
        if "items" in branch:
            children.append(branch["items"])
        if any(_can_normalize(child, root, seen=seen) for child in children):
            return True
    return False


def with_compatible_tool_arguments(agent: Agent) -> Agent:
    """Copy tools per run, preserving schemas, guardrails, and shared originals."""
    patched_tools = []
    for tool in agent.tools:
        if not isinstance(tool, FunctionTool) or getattr(
            tool.on_invoke_tool, "_siada_null_compatible", False
        ):
            patched_tools.append(tool)
            continue
        schema = tool.params_json_schema
        string_fields = _NULL_STRING_FIELDS.get(tool.name, frozenset())
        if not any(
            _can_normalize(field, schema, allow_string=name in string_fields)
            for name, field in schema.get("properties", {}).items()
        ):
            patched_tools.append(tool)
            continue
        patched = copy.copy(tool)
        original = tool.on_invoke_tool

        @wraps(original)
        async def invoke(context, arguments, _tool=tool, _original=original):
            effective = normalize_tool_arguments(_tool, arguments)
            if effective != arguments:
                from siada.foundation import eval_observer
                eval_observer.notify(
                    "tool_arguments", call_id=context.tool_call_id, arguments=effective,
                )
            return await _original(context, effective)

        invoke._siada_null_compatible = True
        patched.on_invoke_tool = invoke
        patched_tools.append(patched)
    if all(new is old for new, old in zip(patched_tools, agent.tools)):
        return agent
    patched_agent = copy.copy(agent)
    patched_agent.tools = patched_tools
    return patched_agent