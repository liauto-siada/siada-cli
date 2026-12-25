"""Post-commit notebook page production, cached decisions and owned code delivery."""

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import uuid
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from siada.services.proactive.db.journal_db import CloudJournalDBService
from siada.services.proactive.files import durable_write, sync_directory
from siada.services.proactive.interactive_agent import decide_interactive_page, generate_interactive_page
from siada.services.proactive.models import ProactiveError, encode
from siada.services.proactive.reviews import ReviewService

logger = logging.getLogger("siada.proactive.interactive")
PAGE_EXTENSIONS = {".html", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".woff", ".woff2"}
PAGE_FOLDERS = {"topic": "theme", "review": "review"}
PAGE_CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'none'; worker-src 'none'; "
    "frame-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'; sandbox allow-scripts"
)


def page_document(content: bytes, version: str, source_ids: list[str] | dict[str, str]) -> bytes:
    """Install the trusted host bridge before any generated scripts execute."""
    bridge = """<script>
(() => {
  const version = VERSION;
  const allowed = new Map(Object.entries(SOURCES));
  const send = (type, extra = {}) => parent.postMessage({type, version, ...extra}, '*');
  const describe = value => {
    try { return String(value ?? '').slice(0, 8000); }
    catch { return 'Unable to describe error'; }
  };
  addEventListener('error', event => send('journal-page-error', {error: {
    kind: 'error',
    message: describe(event.message || 'Resource failed to load'),
    filename: describe(event.filename || event.target?.src || event.target?.href),
    line: event.lineno || 0,
    column: event.colno || 0,
    stack: describe(event.error?.stack),
  }}));
  addEventListener('unhandledrejection', event => send('journal-page-error', {error: {
    kind: 'unhandledrejection',
    message: describe(event.reason?.message ?? event.reason),
    stack: describe(event.reason?.stack),
  }}));
  addEventListener('DOMContentLoaded', () => {
    document.addEventListener('click', event => {
      const control = event.target.closest?.('[data-source-id], a[href^="#journal/"]');
      if (!control) return;
      event.preventDefault();
      const id = control.getAttribute('data-source-id') || control.getAttribute('href')?.slice(9);
      if (allowed.has(id)) send('journal-page-source', {id: allowed.get(id)});
    });
    const resize = () => {
      const body = document.body;
      const height = Math.ceil(Math.max(body.scrollHeight, body.offsetHeight)
        + body.getBoundingClientRect().top + scrollY + (parseFloat(getComputedStyle(body).marginBottom) || 0));
      send('journal-page-resize', {height});
    };
    new ResizeObserver(resize).observe(document.body);
    send('journal-page-ready');
    resize();
  });
})();
</script>""".replace("VERSION", json.dumps(version)).replace(
        "SOURCES", json.dumps(source_ids if isinstance(source_ids, dict) else {id: id for id in source_ids}))
    html = content.decode("utf-8")
    return re.sub(r"(<head(?:\s[^>]*)?>)", lambda m: m[0] + bridge, html, count=1, flags=re.I).encode()


def fingerprint(snapshot: dict) -> str:
    return hashlib.sha256(encode(snapshot).encode()).hexdigest()


def local_page_version(storage, kind: str, local_id: int, version: str) -> Path:
    parent = Path("code") / PAGE_FOLDERS[kind]
    for candidate in (storage.root / parent).glob(f"*/versions/{version}"):
        try:
            root = storage.files.checked(candidate, relative=parent, exists=False)
            metadata = json.loads(storage.files.checked(root / ".page.json", relative=parent).read_text(encoding="utf-8"))
            if isinstance(metadata, dict) and metadata.get("application") == f"{kind}:{local_id}":
                storage.files.checked(root / "index.html", relative=parent)
                return root
        except (ProactiveError, OSError, ValueError):
            continue
    raise ProactiveError("page_not_found", "Local interactive page files are unavailable.", 404)


class PageValidator(HTMLParser):
    """Check source references and local asset paths before publishing model output."""

    def __init__(self, sources: set[str]) -> None:
        super().__init__()
        self.sources = sources
        self.references = set()
        self.script = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script":
            self.script = True
        if tag in {"iframe", "frame", "object", "embed", "base", "form"}:
            raise ValueError(f"Unsupported interactive element: {tag}")
        if tag == "meta" and attributes.get("http-equiv", "").lower() in {"refresh", "content-security-policy"}:
            raise ValueError("The generated page cannot change navigation or its security policy.")
        source = attributes.get("data-source-id")
        if source is None and attributes.get("href", "").startswith("#journal/"):
            source = attributes["href"][9:]
        if source is not None and source not in self.sources:
            raise ValueError("Page refers to an unavailable source record.")
        if source is not None:
            self.references.add(source)
        for name in ("src", "href", "action"):
            value = attributes.get(name, "")
            if not value or value.startswith("#") or (name == "src" and value.startswith("data:image/")):
                continue
            if tag == "a" and name == "href":
                if urlsplit(value).scheme.lower() not in {"", "http", "https"}:
                    raise ValueError("Page links must use ordinary web URLs.")
                continue
            parts = PurePosixPath(value).parts
            if ":" in value or "\\" in value or value.startswith("/") or ".." in parts:
                raise ValueError("Interactive assets must use local relative paths.")


class InteractivePages:
    def __init__(self, runtime, *, decision=None, generator=None) -> None:
        self.runtime, self.storage = runtime, runtime.storage
        self.code_directory = Path("code/cloud" if self.storage._enable_cloud else "code")
        self.decision = decision or decide_interactive_page
        self.generator = generator or generate_interactive_page
        self.state: dict = {}
        # Automatic work is transient. Never restore it as a forced regeneration.
        self._automatic_reviews: dict[tuple[str, str], dict] = {}
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._loop = None
        self._closed = False
        self._needs_auth_rescan = False

    def has_local_page(self, kind: str, object_id: int, url: str | None) -> bool:
        """Check whether the published interactive page asset exists on this machine."""
        if self._needs_auth_rescan:
            self._needs_auth_rescan = False
            self.wake()
        if kind not in {"topic", "review"} or not isinstance(url, str):
            return False
        match = re.fullmatch(
            rf"/api/interactive-pages/{kind}/([1-9][0-9]*)/([a-f0-9]{{32}})/index\.html",
            url,
        )
        if not match:
            return False
        url_id, version = int(match[1]), match[2]
        state = self.state.get(f"{kind}:{object_id}", {})
        folder = state.get("folder")
        if url_id == object_id and folder and (not self.storage._enable_cloud or state.get("version") == version):
            try:
                relative = self.code_directory / PAGE_FOLDERS[kind]
                index = self.storage.files.checked(
                    self.storage.root / folder / "versions" / version / "index.html",
                    relative=relative,
                )
                return index.is_file()
            except ProactiveError:
                pass
        if self.storage._enable_cloud:
            try:
                local_page_version(self.storage, kind, url_id, version)
                self._import_source()
                return True
            except ProactiveError:
                return False
        return False

    def initialize(self) -> None:
        for folder in PAGE_FOLDERS.values():
            self.storage.files.directory(str(self.code_directory / folder))
        cache = self.storage.root / self.code_directory / ".snapshots.json"
        if cache.exists():
            self.storage.files.checked(cache, relative=Path("code"))
            try:
                self.state = json.loads(cache.read_text(encoding="utf-8"))
                if not isinstance(self.state, dict):
                    raise ValueError("Invalid page snapshot cache.")
            except (ValueError, UnicodeError):
                logger.exception("Interactive snapshot cache could not be read")
                self.state = {}
        for state in self.state.values():
            if state.get("regeneration", {}).get("status") == "running":
                state["regeneration"]["status"] = "queued"
        if not self.storage._enable_cloud:
            self._restore_local_pages()

    def _restore_local_pages(self) -> None:
        """Rebuild missing cache entries from published files and retire broken URLs."""
        changed = False
        with self.storage.transaction() as db:
            for kind, table in (("topic", "topics"), ("review", "reviews")):
                parent = self.storage.root / self.code_directory / PAGE_FOLDERS[kind]
                for row in db.all(f"SELECT id,interactive_page_url FROM {table} WHERE has_interactive_page=1"):
                    key = f"{kind}:{row['id']}"
                    prefix = f"/api/interactive-pages/{kind}/{row['id']}/"
                    url = row["interactive_page_url"] or ""
                    match = re.fullmatch(re.escape(prefix) + r"([a-f0-9]{32})/index\.html", url)
                    state = self.state.get(key, {})
                    if match:
                        version = match[1]
                        folders = ([self.storage.root / state["folder"]] if state.get("folder") else [])
                        folders.extend(path.parent.parent for path in parent.glob(f"*/versions/{version}"))
                        for folder in folders:
                            try:
                                if folder.parent != parent:
                                    continue
                                directory = self.storage.files.checked(
                                    folder / "versions" / version,
                                    relative=parent.relative_to(self.storage.root), exists=False,
                                )
                                metadata = json.loads(self.storage.files.checked(directory / ".page.json").read_text(encoding="utf-8"))
                                if not isinstance(metadata, dict) or metadata.get("application") != key:
                                    continue
                                self.storage.files.checked(directory / "index.html")
                            except (ProactiveError, OSError, ValueError):
                                continue
                            relative = str(folder.relative_to(self.storage.root))
                            if (state.get("folder"), state.get("version")) != (relative, version):
                                state.update(folder=relative, version=version)
                                self.state[key] = state
                                changed = True
                            break
                        else:
                            match = None
                    if not match:
                        db.write(f"UPDATE {table} SET has_interactive_page=0,interactive_page_url=NULL WHERE id=?",
                                 (row["id"],))
                        state.pop("version", None)
                        state.pop("handled_hash", None)
                        state.pop("page_data", None)
                        changed = True
        if changed:
            self._save_state()

    def automatic_review_status(self, kind: str, date: str) -> dict | None:
        status = self._automatic_reviews.get((kind, date))
        return status.copy() if status else None

    def regeneration_status(self, object_id: int, kind: str = "topic") -> dict:
        table = "topics" if kind == "topic" else "reviews"
        self.storage.get(table, object_id)
        state = self.state.get(f"{kind}:{object_id}", {})
        after = state.get("after")
        if kind == "review" and after:
            automatic = self.automatic_review_status(after["review_type"], after["start_date"])
            if automatic and automatic["review_id"] == object_id:
                return automatic
        return state.get("regeneration", {"status": "idle"}).copy()

    def supplement_page_status(self, topic_id: int, run_id: str) -> dict:
        key = f"topic:{topic_id}"
        if not any(item["run_id"] == run_id for item in self._supplements(key)):
            return {"status": "succeeded"}
        if not self.storage.get("topics", topic_id)["content_path"]:
            return {"status": "succeeded"}
        state = self.state.get(key, {})
        if state.get("error") and any(item["run_id"] == run_id for item in state.get("supplements", [])):
            return {"status": "page_failed", "error_message": "主题原文已更新，交互页更新失败。"}
        return {"status": "updating_page"}

    def request_regeneration(self, object_id: int, kind: str = "topic") -> dict:
        """Persist explicit generation intent before waking the existing page worker."""
        table = "topics" if kind == "topic" else "reviews"
        label = "主题" if kind == "topic" else "回顾"
        with self.storage.write_files():
            self.storage.get(table, object_id)
            snapshots = self.snapshots()
            key = f"{kind}:{object_id}"
            if snapshots is None:
                raise ProactiveError(f"{kind}_busy", f"{label}正在更新，请稍后重试。", 409)
            if key not in snapshots:
                raise ProactiveError("missing_content", f"请先保存{label}正文再生成交互页面。", 409)
            state = self.state.setdefault(key, {})
            if kind == "review":
                after = snapshots[key]
                self._automatic_reviews.pop((after["review_type"], after["start_date"]), None)
            current = state.get("regeneration", {})
            if current.get("status") in {"queued", "running"}:
                return deepcopy(current)
            state["regeneration"] = {"request_id": uuid.uuid4().hex, "status": "queued"}
            self._save_state()
            self.wake()
            return deepcopy(state["regeneration"])

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.storage.on_application_commit = self.wake
        self._task = asyncio.create_task(self._consume(), name="journal-interactive-pages")
        self.wake()

    def wake(self) -> None:
        if not self._closed and self._loop is not None:
            self._loop.call_soon_threadsafe(self._wake.set)

    async def close(self) -> None:
        self._closed = True
        self.storage.on_application_commit = None
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def snapshots(self) -> dict | None:
        """Read canonical application content and evidence, excluding presentation fields."""
        result = {}
        with self.storage.transaction(write=False) as db:
            # Native file edits in a production run are not ready for presentation yet.
            if self.storage._production_writers:
                return None
            for topic in db.all("SELECT * FROM topics ORDER BY id"):
                content = None
                if topic["content_path"]:
                    try:
                        if isinstance(db, CloudJournalDBService):
                            content = db.topic_content(topic["id"])
                        else:
                            content = self.storage.files.checked(topic["content_path"]).read_text(encoding="utf-8")
                    except (ProactiveError, UnicodeError) as exc:
                        if isinstance(db, CloudJournalDBService) and getattr(exc, "code", None) != "corrupt_file":
                            raise
                        logger.warning("Topic %s has no readable content", topic["id"])
                if not content:
                    continue
                entries = [self.storage._decode(e, "entries") for e in db.all(
                    """SELECT e.* FROM entries e JOIN application_entry_relations r ON r.entry_id=e.id
                    WHERE r.application_type='topic' AND r.application_id=? ORDER BY e.id""", (topic["id"],))]
                result[f"topic:{topic['id']}"] = {
                    "type": "topic", "id": topic["id"], "title": topic["name"], "content": content,
                    "sources": self._sources(entries),
                }
            reviews = ReviewService(self.storage)
            for row in db.all("SELECT id FROM reviews ORDER BY id"):
                review = reviews._detail(db, row["id"])
                result[f"review:{review['id']}"] = {
                    "type": "review", "id": review["id"], "review_type": review["review_type"],
                    "start_date": review["start_date"], "end_date": review["end_date"],
                    "content": review["content"], "sources": self._sources(review["sources"]),
                    "statistics": review["statistics"],
                }
        return result

    @staticmethod
    def _sources(entries) -> list[dict]:
        return [{k: e[k] for k in ("id", "record_type", "content", "occurred_time", "create_time")}
                for e in entries]

    def _only_deleted_sources(self, before: dict | None, after: dict) -> bool:
        """Keep published presentation when only physically deleted notes disappear."""
        if not before:
            return False
        excluded = {"sources", "statistics"}
        if ({k: v for k, v in before.items() if k not in excluded}
                != {k: v for k, v in after.items() if k not in excluded}):
            return False
        old = {entry["id"]: entry for entry in before["sources"]}
        current = {entry["id"]: entry for entry in after["sources"]}
        removed = old.keys() - current.keys()
        if not removed or any(old.get(key) != value for key, value in current.items()):
            return False
        if before.get("statistics", {}).get("actions") != after.get("statistics", {}).get("actions"):
            return False
        with self.storage.transaction(write=False) as db:
            return all(not db.scalar("SELECT 1 FROM entries WHERE id=?", (entry_id,))
                       for entry_id in removed)

    def _save_state(self) -> None:
        target = self.storage.root / self.code_directory / ".snapshots.json"
        self.storage.files.checked(target, relative=self.code_directory, exists=False)
        staged = target.with_name(f".snapshots-{uuid.uuid4().hex}")
        durable_write(staged, encode(self.state).encode())
        os.replace(staged, target)
        sync_directory(target.parent)

    def _import_source(self) -> str:
        try:
            path = self.storage.files.checked(self.storage.root / "journal-cloud-source.json")
            return str(uuid.UUID(json.loads(path.read_text(encoding="utf-8"))["id"]))
        except (ProactiveError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProactiveError("page_not_found", "Local Journal import source is unavailable.", 404) from exc

    def _has_imported_page(self, key: str) -> bool:
        kind, cloud_id = key.split(":")
        table = "topics" if kind == "topic" else "reviews"
        with self.storage.transaction(write=False) as db:
            if not isinstance(db, CloudJournalDBService):
                return False
            url = db.scalar(f"SELECT interactive_page_url FROM {table} WHERE id=? AND has_interactive_page=1",
                            (int(cloud_id),))
            match = re.fullmatch(rf"/api/interactive-pages/{kind}/([1-9][0-9]*)/([a-f0-9]{{32}})/index\.html",
                                 url or "")
            if not match:
                return False
            local_id = int(match[1])
            try:
                local_page_version(self.storage, kind, local_id, match[2])
                source = self._import_source()
            except ProactiveError:
                return False
            return db.imported_ids(source, kind, [local_id]).get(local_id) == int(cloud_id)

    def _supplements(self, key: str) -> list[dict]:
        """Merge cached unfinished feedback with the process-local production handoff."""
        with self.storage.read_files():
            pending = {item["run_id"]: item for item in self.state.get(key, {}).get("supplements", [])}
            pending.update({item["run_id"]: item for item in self.storage._page_supplements.get(key, [])})
            return deepcopy(list(pending.values()))

    def _complete_supplements(self, key: str, supplements: list[dict]) -> None:
        """Acknowledge only the feedback evaluated by the finished page task."""
        with self.storage.write_files():
            completed = {item["run_id"] for item in supplements}
            remaining = [item for item in self.storage._page_supplements.get(key, [])
                         if item["run_id"] not in completed]
            if remaining:
                self.storage._page_supplements[key] = remaining
            else:
                self.storage._page_supplements.pop(key, None)

    async def _consume(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                await self.refresh()
                self._needs_auth_rescan = False
            except asyncio.CancelledError:
                raise
            except ProactiveError as exc:
                if exc.code == "journal_authentication_required":
                    self._needs_auth_rescan = True
                    logger.info("Interactive page scan deferred until Journal authentication is available")
                else:
                    logger.exception("Interactive page scan failed; retry on the next application commit")
            except Exception:
                logger.exception("Interactive page scan failed; retry on the next application commit")

    async def refresh(self) -> None:
        snapshots = await self.runtime.read(self.snapshots)
        if snapshots is None:
            return
        removed = set(self.state) - set(snapshots)
        for key in list(self.state):
            if key not in snapshots:
                old = self.state[key].get("after")
                if old and key.startswith("review:"):
                    self._automatic_reviews.pop((old["review_type"], old["start_date"]), None)
                exists = await self.runtime.call(self._invalidate, key)
                if exists:
                    self.state[key].update(before=self.state[key].get("after"), after=None, handled_hash=None)
                else:
                    self.state.pop(key)
        if removed:
            await self.runtime.call(self._save_state)
        for key, after in snapshots.items():
            # Finish valid work for another application, then rescan before
            # spending model calls on any remaining stale snapshot.
            if self._wake.is_set():
                self._wake.clear()
                latest = await self.runtime.read(self.snapshots)
                if latest is None:
                    return
                if latest != snapshots:
                    self._wake.set()
                    return
            cached = self.state.get(key, {})
            token = fingerprint(after)
            supplements = await self.runtime.read(self._supplements, key)
            regeneration = cached.get("regeneration", {})
            forced = regeneration.get("status") in {"queued", "running"}
            if cached.get("handled_hash") == token and not supplements and not forced:
                continue
            if (self.storage._enable_cloud and not cached.get("handled_hash") and not supplements and not forced
                    and await self.runtime.read(self._has_imported_page, key)):
                # Take the imported publication as the starting point for future edits.
                self.state[key] = {**cached, "after": after, "handled_hash": token}
                await self.runtime.call(self._save_state)
                continue
            if (not forced and not supplements and cached.get("handled_hash")
                    and await self.runtime.read(self._only_deleted_sources, cached.get("after"), after)):
                cached.update(after=after, handled_hash=token)
                await self.runtime.call(self._save_state)
                continue
            before = cached.get("before") if cached.get("after") == after else cached.get("after")
            if key.startswith("review:"):
                self._automatic_reviews.pop((after["review_type"], after["start_date"]), None)
            state = {**cached, "before": before, "after": after, "supplements": supplements}
            state.pop("error", None)
            self.state[key] = state
            if forced:
                regeneration["status"] = "running"
            await self.runtime.call(self._save_state)
            try:
                if not await self._update_current(key, after, token, state):
                    return
                state["handled_hash"] = token
                state.pop("error", None)
                await self.runtime.call(self._complete_supplements, key, supplements)
                state.pop("supplements", None)
                if forced:
                    regeneration.update(status="succeeded")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["error"] = type(exc).__name__
                if forced:
                    regeneration.update(status="failed", error_message="交互页面生成失败，请重试。")
                logger.exception("Interactive page generation failed for %s; business content is saved", key)
            await self.runtime.call(self._save_state)

    async def _evaluate(self, key: str, after: dict, token: str, state: dict) -> None:
        if state.get("regeneration", {}).get("status") == "running":
            if not await self._generate(key, after, token, state):
                raise ValueError("Interactive page input changed before publication.")
            return
        data = {"work_dir": str(self.storage.root), "before": state.get("before"), "after": after,
                "page_data": state.get("page_data")}
        if state.get("supplements"):
            data.update(trigger_reason="topic_supplement", supplements=deepcopy(state["supplements"]))
        decision = await self.decision(deepcopy(data))
        if (not isinstance(decision, dict) or type(decision.get("should_update")) is not bool
                or not isinstance(decision.get("reason"), str)):
            raise ValueError("Interactive decision must contain a boolean and a reason.")
        state["decision"] = decision
        logger.info("Page decision %s: update=%s reason=%s", key, decision["should_update"], decision["reason"])
        if decision["should_update"]:
            period = (after["review_type"], after["start_date"]) if key.startswith("review:") else None
            if not period:
                if not await self._generate(key, after, token, state):
                    raise ValueError("Interactive page input changed before publication.")
                return
            activity = {"status": "running", "review_id": after["id"], "request_id": uuid.uuid4().hex}
            self._automatic_reviews[period] = activity
            try:
                published = await self._generate(key, after, token, state)
            except asyncio.CancelledError:
                self._automatic_reviews.pop(period, None)
                raise
            except Exception:
                activity.update(status="failed", error_message="交互页面生成失败，请重试。")
                raise
            if not published:
                self._automatic_reviews.pop(period, None)
                raise ValueError("Interactive page input changed before publication.")
            activity.update(status="succeeded", version=state["version"])

    async def _update_current(self, key: str, after: dict, token: str, state: dict) -> bool:
        """Cancel obsolete model work and await its cleanup before reading the next snapshot."""
        regeneration = state.get("regeneration")
        work = asyncio.create_task(self._evaluate(key, after, token, state), name=f"journal-page-{key}")
        changed = None
        pending = False
        try:
            while not work.done():
                changed = asyncio.create_task(self._wake.wait(), name="journal-page-change")
                done, _ = await asyncio.wait({work, changed}, return_when=asyncio.FIRST_COMPLETED)
                if changed in done:
                    self._wake.clear()
                    pending = True
                    latest = await self.runtime.read(self.snapshots)
                    # Production writes are incomplete until their final commit.
                    supplements = await self.runtime.read(self._supplements, key)
                    if latest is not None and (
                            latest.get(key) != after or supplements != state.get("supplements", [])
                            or self.state.get(key, {}).get("regeneration") is not regeneration):
                        logger.info("Page task %s superseded by committed application data; cancelling", key)
                        work.cancel()
                        try:
                            await work
                        except asyncio.CancelledError:
                            if asyncio.current_task().cancelling():
                                raise
                        return False
                changed.cancel()
                await asyncio.gather(changed, return_exceptions=True)
                changed = None
            await work
            latest = await self.runtime.read(self.snapshots)
            supplements = await self.runtime.read(self._supplements, key)
            if latest is None:
                return False
            if (latest.get(key) != after or supplements != state.get("supplements", [])
                    or self.state.get(key, {}).get("regeneration") is not regeneration):
                pending = True
                return False
            return True
        finally:
            tasks = [work] + ([changed] if changed is not None else [])
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if pending:
                self._wake.set()

    def _invalidate(self, key: str) -> bool:
        kind, object_id = key.split(":")
        table = "topics" if kind == "topic" else "reviews"
        with self.storage.write_files():
            with self.storage.transaction() as db:
                exists = db.scalar(f"SELECT id FROM {table} WHERE id=?", (int(object_id),)) is not None
                db.write(f"""UPDATE {table} SET has_interactive_page=0,interactive_page_url=NULL WHERE id=?
                               AND (has_interactive_page<>0 OR interactive_page_url IS NOT NULL)""", (int(object_id),))
            if self.state[key].get("regeneration", {}).get("status") in {"queued", "running"}:
                self.state[key]["regeneration"].update(
                    status="failed", error_message="主题正文已不可用，请保存正文后重试。")
            if not exists and self.state[key].get("folder"):
                folder = self.storage.files.checked(self.storage.root / self.state[key]["folder"],
                                                    relative=self.code_directory / PAGE_FOLDERS[kind], exists=False)
                if folder.is_dir():
                    shutil.rmtree(folder)
            if not exists:
                self.storage._page_supplements.pop(key, None)
        return exists

    def _workspace(self, key: str, after: dict) -> Path:
        parent = self.code_directory / PAGE_FOLDERS[after["type"]]
        previous = self.state[key].get("folder")
        if previous and Path(previous).parent == parent:
            return self.storage.files.directory(previous)
        if after["type"] == "topic":
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", after["title"]).strip(" .")[:60] or "主题"
        else:
            name = after["start_date"]
            if after["end_date"] != name:
                name += "_" + after["end_date"]
        relative = (parent / name).as_posix()
        used = {value.get("folder") for value in self.state.values()}
        if relative in used or (self.storage.root / relative).exists():
            relative += f"-{after['id']}"
        folder = self.storage.files.directory(relative)
        self.state[key]["folder"] = relative
        return folder

    async def _generate(self, key: str, after: dict, token: str, state: dict) -> bool:
        folder = await self.runtime.call(self._workspace, key, after)
        await self.runtime.call(self._save_state)
        build_id = uuid.uuid4().hex
        staging = folder / f".build-{build_id}"
        try:
            # Keep the path before admitting directory creation. If cancellation
            # arrives during shielded storage I/O, cleanup queues behind that I/O.
            await self.runtime.call(self.storage.files.directory, str(staging.relative_to(self.storage.root)))
            data = {"application": after, "previous_application": state.get("before")}
            if state.get("supplements"):
                data.update(trigger_reason="topic_supplement", supplements=deepcopy(state["supplements"]))
            if state.get("version"):
                old = folder / "versions" / state["version"] / "index.html"
                if old.exists():
                    data["previous_html"] = await self.runtime.call(
                        lambda: self.storage.files.checked(old, relative=Path("code")).read_text(encoding="utf-8"))
                    await self.runtime.call(self._copy_code, old.parent, staging)
            for attempt in range(2):
                await self.generator(staging, data)
                try:
                    await self.runtime.call(self._validate_code, staging, after)
                    break
                except (ValueError, ProactiveError) as exc:
                    if attempt:
                        raise
                    data["validation_error"] = str(exc)
            published = await self.runtime.call(self._publish, key, after, token, folder, staging, build_id)
            if published:
                state.update(version=build_id, page_data=after)
            else:
                self.wake()
            return published
        finally:
            await self.runtime.call(self._remove_build, staging, internal=True)

    def _remove_build(self, staging: Path) -> None:
        self.storage.files.checked(staging, relative=Path("code"), exists=False)
        if staging.exists():
            shutil.rmtree(staging)

    def _copy_code(self, previous: Path, staging: Path) -> None:
        """Preserve local dependencies when the coding agent updates an existing page."""
        for source in previous.rglob("*"):
            self.storage.files.checked(source, relative=previous.relative_to(self.storage.root), exists=False)
            if source.is_file() and source.suffix.lower() in PAGE_EXTENSIONS:
                target = staging / source.relative_to(previous)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)

    def _validate_code(self, directory: Path, snapshot: dict) -> None:
        files = list(directory.rglob("*"))
        total = 0
        for path in files:
            self.storage.files.checked(path, relative=directory.relative_to(self.storage.root), exists=False)
            if path.is_file():
                if path.suffix.lower() not in PAGE_EXTENSIONS or any(p.startswith(".") for p in path.relative_to(directory).parts):
                    raise ValueError("Unsupported generated asset.")
                total += path.stat().st_size
        if total > 5_000_000 or len(files) > 100:
            raise ValueError("Interactive page exceeds the artifact limit.")
        entry = self.storage.files.checked(directory / "index.html")
        text = entry.read_text(encoding="utf-8")
        if not all(re.search(rf"<{tag}[\s>]", text, re.I) for tag in ("html", "head", "body")):
            raise ValueError("Expected a complete index.html document.")
        parser = PageValidator({str(s["id"]) for s in snapshot["sources"]})
        parser.feed(text)
        if snapshot["sources"] and not parser.references:
            raise ValueError("The interactive page must provide controls linking to its source records.")

    def _publish(self, key, after, token, folder, staging, version) -> bool:
        with self.storage.write_files():
            current = self.snapshots()
            if (current is None or key not in current or fingerprint(current[key]) != token
                    or self._supplements(key) != self.state[key].get("supplements", [])):
                return False
            versions = self.storage.files.directory(str(folder.relative_to(self.storage.root) / "versions"))
            target = versions / version
            os.replace(staging, target)
            sync_directory(versions)
            kind, object_id = key.split(":")
            table = "topics" if kind == "topic" else "reviews"
            url = f"/api/interactive-pages/{kind}/{object_id}/{version}/index.html"
            metadata = {"application": key, "input_hash": token, "sources": [str(s["id"]) for s in after["sources"]]}
            durable_write(target / ".page.json", encode(metadata).encode())
            with self.storage.transaction() as db:
                db.write(f"UPDATE {table} SET has_interactive_page=1,interactive_page_url=? WHERE id=?",
                           (url, int(object_id)))
            return True

    def topic_export_layout(self, topic_id: int) -> str:
        version = self.state.get(f"topic:{topic_id}", {}).get("version")
        if not version:
            return ""
        try:
            content, _, _ = self.asset("topic", topic_id, version, "index.html")
        except (ProactiveError, FileNotFoundError):
            return ""

        from bs4 import BeautifulSoup
        from markdownify import MarkdownConverter

        page = BeautifulSoup(content.decode("utf-8"), "html.parser")
        for element in page.select("head,script,style,svg,img,noscript"):
            element.decompose()
        for element in page.select("summary, [role=tab], button"):
            element.name = "h3"
        return MarkdownConverter(heading_style="ATX").convert_soup(page).strip()[:32000]

    def asset(self, kind: str, object_id: int, version: str, asset: str) -> tuple[bytes, str, list[str] | dict[str, str]]:
        if kind not in {"topic", "review"} or not re.fullmatch(r"[a-f0-9]{32}", version):
            raise ProactiveError("page_not_found", "Interactive page not found.", 404)
        parts = PurePosixPath(asset).parts
        if not parts or "\\" in asset or asset.startswith("/") or any(p.startswith(".") for p in parts):
            raise ProactiveError("page_not_found", "Interactive asset not found.", 404)
        table = "topics" if kind == "topic" else "reviews"
        url = f"/api/interactive-pages/{kind}/{object_id}/{version}/index.html"
        with self.storage.read_files(), self.storage.transaction(write=False) as db:
            row = db.one(f"SELECT * FROM {table} WHERE id=? AND has_interactive_page=1 AND interactive_page_url=?",
                         (object_id, url))
            state = self.state.get(f"{kind}:{object_id}", {})
            folder = state.get("folder")
            source = None
            if row and folder and (not isinstance(db, CloudJournalDBService) or state.get("version") == version):
                relative = self.code_directory / PAGE_FOLDERS[kind]
                root = self.storage.files.checked(self.storage.root / folder / "versions" / version,
                                                  relative=relative, exists=False)
            elif isinstance(db, CloudJournalDBService):
                root = local_page_version(self.storage, kind, object_id, version)
                source = self._import_source()
                cloud_id = db.imported_ids(source, kind, [object_id]).get(object_id)
                row = db.one(f"SELECT * FROM {table} WHERE id=? AND has_interactive_page=1 AND interactive_page_url=?",
                             (cloud_id, url)) if cloud_id is not None else None
            if row is None:
                raise ProactiveError("page_not_found", "Interactive page was replaced or removed.", 404)
            if not folder and source is None:
                raise ProactiveError("page_not_found", "Interactive code is unavailable.", 404)
            path = self.storage.files.checked(root.joinpath(*parts), relative=root.relative_to(self.storage.root))
            if path.suffix.lower() not in PAGE_EXTENSIONS:
                raise ProactiveError("page_not_found", "Interactive asset not found.", 404)
            metadata = json.loads(self.storage.files.checked(root / ".page.json").read_text(encoding="utf-8"))
            if metadata.get("application") != f"{kind}:{object_id}":
                raise ProactiveError("page_not_found", "Interactive code is unavailable.", 404)
            row = self.storage._decode(row, table)
            sources = metadata["sources"]
            source_ids = (ReviewService(self.storage).summary_source_ids(db, row["source_review_ids"])
                          if kind == "review" and row["source_review_ids"]
                          else self.storage._related_ids(db, kind, row["id"]))
            # Deleted notes do not revoke pages. Existing notes explicitly unlinked from the application still do.
            if source is not None:
                mapped = db.imported_ids(source, "entry", list(map(int, sources)))
                sources = {str(local): str(cloud) for local, cloud in mapped.items()}
                remaining = set(sources.values())
            else:
                remaining = {entry_id for entry_id in sources
                             if db.scalar("SELECT 1 FROM entries WHERE id=?", (int(entry_id),))}
            if not remaining.issubset(map(str, source_ids)):
                raise ProactiveError("page_not_found", "Interactive sources changed; read the current text.", 404)
            media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return path.read_bytes(), media_type, sources