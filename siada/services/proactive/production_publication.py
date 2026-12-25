"""Atomic business publication with recoverable fixed-path Markdown replacement."""

import json
import os
import shutil
from pathlib import Path

from siada.services.proactive.files import durable_write, sync_directory
from siada.services.proactive.models import ProactiveError


def recover_production_files(storage) -> None:
    """Restore uncommitted file replacements; retain legacy run recovery on upgrade."""
    for directory in storage.root.glob("tmp/production-*"):
        storage.files.checked(directory, exists=False)
        manifest = directory / "manifest.json"
        if not manifest.exists():
            shutil.rmtree(directory)
            continue
        storage.files.checked(manifest, relative=directory.relative_to(storage.root))
        intent = json.loads(manifest.read_text(encoding="utf-8"))
        with storage.transaction(write=False) as db:
            if "writeId" in intent:
                pending = db.scalar("SELECT 1 FROM file_publications WHERE write_id=?", (intent["writeId"],))
            else:
                pending = not intent.get("committed", False)
        if pending:
            for item in reversed(intent["files"]):
                relative = Path(item["target"])
                if not (
                    len(relative.parts) == 2 and relative.parts[0] == "topics" and relative.suffix == ".md"
                    or len(relative.parts) == 3 and relative.parts[0] in {"topics", "goals"}
                    and relative.parts[2] in {"content.md", "overview.md", "detailed.md"}
                ):
                    raise ProactiveError("invalid_file_path", "Invalid production recovery target.", 503)
                target = storage.files.checked(storage.root / relative, exists=False)
                if item["previous"] is not None:
                    previous = storage.files.checked(directory / item["previous"],
                                                     relative=directory.relative_to(storage.root))
                    restored = directory / "restore"
                    if restored.exists():
                        restored.unlink()
                    durable_write(restored, previous.read_bytes())
                    os.replace(restored, target)
                elif target.exists():
                    target.unlink()
                sync_directory(target.parent)
            if "writeId" in intent:
                with storage.transaction() as db:
                    db.write("DELETE FROM file_publications WHERE write_id=?", (intent["writeId"],))
        shutil.rmtree(directory)