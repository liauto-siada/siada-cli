#!/usr/bin/env python3
"""Session-isolated loopback image-deduplication proxy for OpenAI-compatible vLLM API.

Eliminates redundant multi-MB base64 screenshot re-uploads over SSH tunnels on every
multi-turn request while preserving 100% byte-for-byte identical vLLM KV-cache and
multimodal-cache prefixes AND strictly isolating concurrent testers by session_id.

Protocol:
  - Client identifies its session via HTTP header `X-SkyDive-Session-Id: <session_id>`
    (fallback: JSON body `"user"`, else `"default"`).
  - Client sends new images as:
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,...", "cache_key": "<sha256>"}}
    Proxy stores `session_cache[session_id][sha256] = url` in a per-session LRU dict and
    strips `cache_key` before forwarding.
  - Client sends already-uploaded historical images as:
      {"type": "image_url", "image_url": {"url": "cache://<sha256>"}}
    Proxy expands `cache://<sha256>` back to the exact original `data:image/jpeg;base64,...`
    string in <0.2ms before forwarding to `http://127.0.0.1:8000`.
  - If any `cache://<sha256>` is missing (e.g. proxy restarted or session evicted), proxy
    returns HTTP 409 JSON `{"missing_keys": [...]}` so the client transparently re-uploads
    only the missing frames on retry.
  - `DELETE /_dedup_session/{session_id}` frees a session's cached screenshots immediately.
"""
from __future__ import annotations

import argparse
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

MAX_SESSIONS = 128
MAX_IMAGES_PER_SESSION = 512
SESSION_TTL_S = 7200.0
_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_session_id(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return "default"
    cleaned = _SAFE_SID_RE.sub("_", raw.strip())[:96]
    return cleaned or "default"


class _ImageLRU:
    def __init__(self, max_items: int = MAX_IMAGES_PER_SESSION) -> None:
        self._max = max_items
        self._store: OrderedDict[str, str] = OrderedDict()
        self.last_seen: float = time.monotonic()

    def put(self, key: str, value: str) -> None:
        self.last_seen = time.monotonic()
        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = value
        while len(self._store) > self._max:
            self._store.popitem(last=False)

    def get(self, key: str) -> str | None:
        self.last_seen = time.monotonic()
        val = self._store.get(key)
        if val is not None:
            self._store.move_to_end(key)
        return val

    def __len__(self) -> int:
        return len(self._store)


class _SessionImageCache:
    """Per-session LRU image store so multiple concurrent users never evict each other."""

    def __init__(
        self,
        *,
        max_sessions: int = MAX_SESSIONS,
        max_images_per_session: int = MAX_IMAGES_PER_SESSION,
        session_ttl_s: float = SESSION_TTL_S,
    ) -> None:
        self.max_sessions = max_sessions
        self.max_images_per_session = max_images_per_session
        self.session_ttl_s = session_ttl_s
        self._sessions: OrderedDict[str, _ImageLRU] = OrderedDict()

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [
            sid
            for sid, bucket in self._sessions.items()
            if (now - bucket.last_seen) > self.session_ttl_s
        ]
        for sid in expired:
            self._sessions.pop(sid, None)

    def bucket(self, session_id: str) -> _ImageLRU:
        self._evict_expired()
        sid = _sanitize_session_id(session_id)
        b = self._sessions.get(sid)
        if b is None:
            b = _ImageLRU(max_items=self.max_images_per_session)
            self._sessions[sid] = b
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
        else:
            b.last_seen = time.monotonic()
            self._sessions.move_to_end(sid)
        return b

    def release(self, session_id: str) -> bool:
        sid = _sanitize_session_id(session_id)
        return self._sessions.pop(sid, None) is not None

    def total_images(self) -> int:
        self._evict_expired()
        return sum(len(b) for b in self._sessions.values())

    def active_sessions(self) -> int:
        self._evict_expired()
        return len(self._sessions)


def create_proxy_app(
    upstream: str = "http://127.0.0.1:8000",
    *,
    max_sessions: int = MAX_SESSIONS,
    max_images_per_session: int = MAX_IMAGES_PER_SESSION,
    session_ttl_s: float = SESSION_TTL_S,
) -> Starlette:
    upstream = upstream.rstrip("/")
    cache = _SessionImageCache(
        max_sessions=max_sessions,
        max_images_per_session=max_images_per_session,
        session_ttl_s=session_ttl_s,
    )
    client = httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=10.0))

    def _resolve_session_id(request: Request, body: dict[str, Any]) -> str:
        hdr = request.headers.get("x-skydive-session-id")
        if hdr:
            return _sanitize_session_id(hdr)
        user_field = body.get("user")
        if isinstance(user_field, str) and user_field.strip():
            return _sanitize_session_id(user_field)
        return "default"

    def _hydrate_payload(session_id: str, obj: dict[str, Any]) -> list[str]:
        bucket = cache.bucket(session_id)
        missing: list[str] = []
        messages = obj.get("messages")
        if not isinstance(messages, list):
            return missing
        for msg in messages:
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "image_url":
                    continue
                iu = part.get("image_url")
                if not isinstance(iu, dict):
                    continue
                url = iu.get("url")
                ckey = iu.pop("cache_key", None)
                if isinstance(url, str) and url.startswith("cache://"):
                    key = url[len("cache://") :]
                    full = bucket.get(key)
                    if full is None:
                        missing.append(key)
                    else:
                        iu["url"] = full
                elif isinstance(ckey, str) and ckey and isinstance(url, str):
                    bucket.put(ckey, url)
        return missing

    async def dedup_health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "image_dedup": True,
                "session_isolated": True,
                "active_sessions": cache.active_sessions(),
                "cached_images": cache.total_images(),
                "max_sessions": cache.max_sessions,
                "max_images_per_session": cache.max_images_per_session,
                "upstream": upstream,
            }
        )

    async def release_session(request: Request) -> JSONResponse:
        sid = request.path_params.get("session_id", "")
        removed = cache.release(sid)
        return JSONResponse({"ok": True, "session_id": _sanitize_session_id(sid), "released": removed})

    async def proxy_chat(request: Request) -> Response:
        body = await request.json()
        session_id = _resolve_session_id(request, body)
        missing = _hydrate_payload(session_id, body)
        if missing:
            return JSONResponse(
                {"error": "missing_image_cache_keys", "session_id": session_id, "missing_keys": missing},
                status_code=409,
            )

        headers = {"Content-Type": "application/json"}
        if auth := request.headers.get("authorization"):
            headers["Authorization"] = auth

        url = f"{upstream}/v1/chat/completions"
        if body.get("stream"):
            req = client.build_request("POST", url, headers=headers, json=body)
            resp = await client.send(req, stream=True)

            async def _gen():
                try:
                    async for chunk in resp.aiter_bytes():
                        yield chunk
                finally:
                    await resp.aclose()

            return StreamingResponse(
                _gen(),
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "text/event-stream"),
            )

        resp = await client.post(url, headers=headers, json=body)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def proxy_passthrough(request: Request) -> Response:
        path = request.url.path
        if request.url.query:
            path += f"?{request.url.query}"
        headers = {}
        if auth := request.headers.get("authorization"):
            headers["Authorization"] = auth
        if ct := request.headers.get("content-type"):
            headers["Content-Type"] = ct
        body = await request.body()
        resp = await client.request(request.method, f"{upstream}{path}", headers=headers, content=body or None)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    @asynccontextmanager
    async def _lifespan(_app: Starlette):
        try:
            yield
        finally:
            await client.aclose()

    return Starlette(
        routes=[
            Route("/_dedup_health", dedup_health, methods=["GET"]),
            Route("/_dedup_session/{session_id}", release_session, methods=["DELETE"]),
            Route("/v1/chat/completions", proxy_chat, methods=["POST"]),
            Route("/{path:path}", proxy_passthrough, methods=["GET", "POST", "PUT", "DELETE"]),
        ],
        lifespan=_lifespan,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Session-Isolated vLLM Image-Dedup Proxy")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8002)
    ap.add_argument("--upstream", default="http://127.0.0.1:8000")
    ap.add_argument("--max-sessions", type=int, default=MAX_SESSIONS)
    ap.add_argument("--max-images-per-session", type=int, default=MAX_IMAGES_PER_SESSION)
    ap.add_argument("--session-ttl-s", type=float, default=SESSION_TTL_S)
    args = ap.parse_args()
    uvicorn.run(
        create_proxy_app(
            args.upstream,
            max_sessions=args.max_sessions,
            max_images_per_session=args.max_images_per_session,
            session_ttl_s=args.session_ttl_s,
        ),
        host=args.host,
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
