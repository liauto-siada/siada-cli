"""Deterministic agent actions using real database and native patch implementations."""

from pathlib import Path
from types import SimpleNamespace

from agents import RunContextWrapper
from agents.editor import ApplyPatchOperation

from siada.tools.coder.native_file_tools import SiadaNativeApplyPatchEditor


def write_native_file(root, path, text):
    target = Path(path)
    editor = SiadaNativeApplyPatchEditor()
    wrapper = RunContextWrapper(SimpleNamespace(root_dir=str(root), siadaignore_controller=None))
    if target.exists():
        diff = "@@\n" + "".join("-" + line + "\n" for line in target.read_text().splitlines())
        diff += "".join("+" + line + "\n" for line in text.splitlines())
        result = editor.update_file(ApplyPatchOperation(
            type="update_file", path=str(target), diff=diff, ctx_wrapper=wrapper,
        ))
    else:
        result = editor.create_file(ApplyPatchOperation(
            type="create_file", path=str(target),
            diff="".join("+" + line + "\n" for line in text.splitlines()), ctx_wrapper=wrapper,
        ))
    assert result.status == "completed", result.output


async def save_topic(database, entries, name="阅读", text=None):
    existing = await database({"operation": "query", "sql": "SELECT * FROM topics WHERE name=?",
                               "parameters": [name]})
    response = ({"row": existing["rows"][0]} if existing["rows"] else await database(
        {"operation": "insert", "table": "topics", "values": {"name": name}}))
    topic = response["row"]
    for entry in entries:
        await database({"operation": "insert", "table": "application_entry_relations", "values": {
            "application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"],
        }})
    target = database.storage.root / "topics" / f"{name}.md"
    text = text or f"# {name}\n\n" + "\n".join(f"[原文](#journal/{e['id']})" for e in entries)
    write_native_file(database.storage.root, target, text)
    return await database({"operation": "update", "table": "topics", "id": topic["id"],
                           "values": {"content_path": str(target)}})


async def save_review(database, snapshot, content):
    values = {k: snapshot[k] for k in ("review_type", "start_date", "end_date")}
    values["content"] = content
    current = snapshot.get("current")
    request = {"operation": "update" if current else "insert", "table": "reviews", "values": values,
               "source_entry_ids": [entry["id"] for entry in snapshot["entries"]]}
    if current:
        request.update(id=current["id"], values={"content": values["content"]})
    return await database(request)