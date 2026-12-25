"""Starlette HTTP + Full-Duplex WebSocket API for Skydive-Agent 7x24 runtime.

Supports strict multi-session isolation so multiple concurrent testers/clients never
share KV-cache history, screenshots, VAD state, or active tasks:
  - Pass `X-SkyDive-Session-Id: <id>` header, `?session_id=<id>` query param, or
    `"session_id": "<id>"` in JSON POST bodies to route to an isolated session runtime.
  - Omitting `session_id` routes to the default runtime (100% backward compatible).
  - `/v1/session` (native macOS App WebSocket) always allocates a fresh unique `s_<hex>`
    session with isolated memory, `runs/<session_id>/history.txt`, and dedup proxy bucket.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import re
import signal
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..actions.android_executor import list_android_devices
from ..actions.executor import check_platform_permissions, normalize_device_target
from ..agent.runtime import SkyDiveRuntime
from ..config import AppConfig, sanitize_ascii_field
from ..context.history_store import HistoryStore
from .console_ui import CONSOLE_HTML
from .skydive_session import SkydiveAppSession

_SAFE_SID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_UNICODE_DASH_RE = re.compile(r"[\u2010-\u2015\u2212\ufe58\ufe63\uff0d]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")


def _clean_ascii_field(raw: str) -> str:
    return sanitize_ascii_field(raw)


def _sanitize_session_id(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = _SAFE_SID_RE.sub("_", raw.strip()).strip(".")[:96]
    if not cleaned or cleaned in ("default", ".", ".."):
        return None
    return cleaned


class SessionManager:
    """Manages isolated `SkyDiveRuntime` instances keyed by `session_id`."""

    def __init__(self, base_runtime: SkyDiveRuntime) -> None:
        self.base = base_runtime
        self._sessions: dict[str, SkyDiveRuntime] = {}
        self._app_sessions: dict[str, SkydiveAppSession] = {}

    def get(self, session_id: str | None) -> SkyDiveRuntime:
        sid = _sanitize_session_id(session_id)
        if sid is None or sid == self.base.session_id:
            return self.base
        rt = self._sessions.get(sid)
        if rt is None:
            cfg = copy.deepcopy(self.base.cfg)
            session_llm = (
                self.base.llm.for_slot(sid, cfg.llm)
                if cfg.agent.intent_enabled and hasattr(self.base.llm, "for_slot")
                else self.base.llm.for_session(sid)
                if hasattr(self.base.llm, "for_session")
                else self.base.llm
            )
            rt = SkyDiveRuntime(
                cfg,
                llm=session_llm,
                asr=self.base.asr,
                executor=self.base.executor if self.base._custom_executor else None,
                history=HistoryStore(cfg.context.runs_dir, session_id=sid),
                frame_provider=self.base._frame_provider,
            )
            if cfg.agent.intent_enabled:
                rt._owns_llm = session_llm is not self.base.llm
            self._sessions[sid] = rt
        return rt

    def register_app_session(self, session: SkydiveAppSession) -> None:
        self._app_sessions[session.session_id] = session

    def unregister_app_session(self, session_id: str) -> None:
        self._app_sessions.pop(session_id, None)

    async def delete(self, session_id: str) -> bool:
        sid = _sanitize_session_id(session_id)
        if sid is None:
            return False
        rt = self._sessions.pop(sid, None)
        if rt is None:
            return False
        await rt.aclose()
        return True

    def list_sessions(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [
            {
                "session_id": self.base.session_id,
                "kind": "default",
                "state": self.base._state,
                "tasks_processed": self.base._tasks_processed,
                "context": self.base.memory.stats(),
            }
        ]
        for sid, rt in self._sessions.items():
            out.append(
                {
                    "session_id": sid,
                    "kind": "api",
                    "state": rt._state,
                    "tasks_processed": rt._tasks_processed,
                    "context": rt.memory.stats(),
                }
            )
        for sid, sess in self._app_sessions.items():
            out.append(
                {
                    "session_id": sid,
                    "kind": "app",
                    "state": sess.runtime._state,
                    "tasks_processed": sess.runtime._tasks_processed,
                    "context": sess.runtime.memory.stats(),
                }
            )
        return out

    def active_count(self) -> int:
        return 1 + len(self._sessions) + len(self._app_sessions)

    async def aclose_all(self) -> None:
        for sid in list(self._sessions.keys()):
            rt = self._sessions.pop(sid, None)
            if rt is not None:
                await rt.aclose()
        await self.base.aclose()


def _extract_session_id(conn: Request | WebSocket, body: dict[str, Any] | None = None) -> str | None:
    hdr = conn.headers.get("x-skydive-session-id")
    if hdr:
        return hdr
    qp = conn.query_params.get("session_id")
    if qp:
        return qp
    if isinstance(body, dict) and isinstance(body.get("session_id"), str):
        return body["session_id"]
    return None


def _is_loopback_request(req: Request) -> bool:
    host = (req.client.host if req.client else "") or ""
    return host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "testclient")


def create_app(cfg: AppConfig | None = None, *, runtime: SkyDiveRuntime | None = None) -> Starlette:
    rt = runtime or SkyDiveRuntime(cfg)
    sessions = SessionManager(rt)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        if hasattr(rt.asr, "prewarm"):
            asyncio.create_task(_safe_prewarm(rt.asr))
        try:
            yield
        finally:
            await sessions.aclose_all()

    async def _safe_prewarm(asr_obj: Any) -> None:
        try:
            await asr_obj.prewarm()
        except Exception as exc:
            print(f"[ASR] Startup prewarm warning: {exc}", flush=True)

    async def health(req: Request) -> JSONResponse:
        target = sessions.get(_extract_session_id(req))
        data = target.status()
        data["active_sessions"] = sessions.active_count()
        return JSONResponse(data)

    async def get_config(_req: Request) -> JSONResponse:
        siada_status: dict[str, Any] = {}
        if rt.cfg.llm.source == "siada":
            bridge = getattr(rt.llm, "siada_bridge", None)
            if bridge is not None:
                try:
                    siada_status = await asyncio.wait_for(bridge.status(rt.cfg.llm.siada_model), timeout=4.0)
                except RuntimeError as exc:
                    siada_status = {"error": str(exc)[:240]}
                except Exception:
                    siada_status = {"error": "无法连接 Siada CLI provider，请确认 CLI 已安装并登录。"}
        siada_asr_status: dict[str, Any] = {}
        if rt.cfg.asr.mode.strip().lower() == "siada":
            status_fn = getattr(rt.asr, "siada_status", None)
            if callable(status_fn):
                try:
                    siada_asr_status = await asyncio.wait_for(status_fn(), timeout=4.0)
                except RuntimeError as exc:
                    siada_asr_status = {"error": str(exc)[:240]}
                except Exception:
                    siada_asr_status = {"error": "无法连接 Siada CLI 语音识别服务，请确认 CLI 已安装并登录。"}
        return JSONResponse(
            {
                "url": rt.cfg.llm.base_url,
                "model": rt.cfg.llm.model,
                "has_token": bool(rt.cfg.llm.api_key()),
                "asr_has_token": bool(rt.cfg.asr.api_key()),
                "llm": {
                    "source": rt.cfg.llm.source,
                    "siada_model": rt.cfg.llm.siada_model,
                    "siada": siada_status,
                    "dialect": rt.cfg.llm.dialect,
                    "base_url": rt.cfg.llm.base_url,
                    "model": rt.cfg.llm.model,
                    "has_api_key": bool(rt.cfg.llm.api_key()),
                },
                "asr": {
                    "mode": rt.cfg.asr.mode,
                    "siada": siada_asr_status,
                    "endpoint": rt.cfg.asr.endpoint,
                    "model": rt.cfg.asr.model,
                    "has_api_key": bool(rt.cfg.asr.api_key()),
                },
            }
        )

    async def get_siada_models(_req: Request) -> JSONResponse:
        bridge = getattr(rt.llm, "siada_bridge", None)
        if bridge is None:
            return JSONResponse({"error": "无法连接 Siada CLI provider。"}, status_code=503)
        try:
            models = await asyncio.wait_for(bridge.list_models(), timeout=12.0)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)[:240]}, status_code=503)
        except TimeoutError:
            return JSONResponse({"error": "读取模型列表超时，请稍后重试。"}, status_code=503)
        return JSONResponse({"models": models})

    async def update_config(req: Request) -> JSONResponse:
        body = await req.json()
        llm_in = dict(body.get("llm")) if isinstance(body.get("llm"), dict) else {}
        asr_in = dict(body.get("asr")) if isinstance(body.get("asr"), dict) else {}
        # Support flat shorthand keys (`url`/`base_url`, `model`, `llm_api_key`/`token`/`api_key`, `asr_url`, `asr_model`, `asr_api_key`/`asr_token`)
        for src_k, dst_k in (
            ("source", "source"),
            ("siada_model", "siada_model"),
            ("url", "base_url"),
            ("base_url", "base_url"),
            ("model", "model"),
            ("llm_api_key", "api_key"),
            ("llm_token", "api_key"),
            ("token", "api_key"),
            ("api_key", "api_key"),
            ("dialect", "dialect"),
        ):
            if dst_k not in llm_in and isinstance(body.get(src_k), str):
                llm_in[dst_k] = body[src_k]
        if "base_url" not in llm_in and isinstance(llm_in.get("url"), str):
            llm_in["base_url"] = llm_in["url"]
        if "api_key" not in llm_in and isinstance(llm_in.get("token"), str):
            llm_in["api_key"] = llm_in["token"]
        for src_k, dst_k in (
            ("asr_mode", "mode"),
            ("asr_url", "endpoint"),
            ("asr_endpoint", "endpoint"),
            ("asr_model", "model"),
            ("asr_token", "api_key"),
            ("asr_api_key", "api_key"),
        ):
            if dst_k not in asr_in and isinstance(body.get(src_k), str):
                asr_in[dst_k] = body[src_k]
        if "endpoint" not in asr_in and isinstance(asr_in.get("url"), str):
            asr_in["endpoint"] = asr_in["url"]
        if "api_key" not in asr_in and isinstance(asr_in.get("token"), str):
            asr_in["api_key"] = asr_in["token"]

        if llm_in.get("source") not in (None, "custom", "siada"):
            return JSONResponse({"error": "invalid model source"}, status_code=400)
        if "siada_model" in llm_in and not isinstance(llm_in["siada_model"], str):
            return JSONResponse({"error": "无效的语音模型设置。"}, status_code=400)
        selected_model = _clean_ascii_field(llm_in.get("siada_model", rt.cfg.llm.siada_model))
        source = llm_in.get("source") or rt.cfg.llm.source
        if selected_model and source == "siada" and (
            selected_model != rt.cfg.llm.siada_model or rt.cfg.llm.source != "siada"
        ):
            bridge = getattr(rt.llm, "siada_bridge", None)
            if bridge is None:
                return JSONResponse({"error": "无法连接 Siada CLI provider。"}, status_code=503)
            try:
                await asyncio.wait_for(bridge.status(selected_model), timeout=4.0)
            except RuntimeError as exc:
                return JSONResponse({"error": str(exc)[:240]}, status_code=400)
            except TimeoutError:
                return JSONResponse({"error": "验证模型超时，请稍后重试。"}, status_code=503)

        all_rts = [rt, *sessions._sessions.values(), *(s.runtime for s in sessions._app_sessions.values())]
        for r in all_rts:
            if llm_in.get("source") in ("custom", "siada"):
                r.cfg.llm.source = llm_in["source"]
            if "siada_model" in llm_in:
                r.cfg.llm.siada_model = selected_model
            if isinstance(llm_in.get("dialect"), str) and llm_in["dialect"].strip():
                r.cfg.llm.dialect = llm_in["dialect"].strip()
            if isinstance(llm_in.get("base_url"), str) and _clean_ascii_field(llm_in["base_url"]):
                r.cfg.llm.base_url = _clean_ascii_field(llm_in["base_url"]).rstrip("/")
                for client in (r.llm, r.intent.standby) if r.intent else (r.llm,):
                    if hasattr(client, "_dedup_checked"):
                        client._dedup_checked = False
                        client._dedup_enabled = False
                        client._uploaded_img_keys.clear()
            if isinstance(llm_in.get("model"), str) and _clean_ascii_field(llm_in["model"]):
                r.cfg.llm.model = _clean_ascii_field(llm_in["model"])
            if isinstance(llm_in.get("api_key"), str):
                val = _clean_ascii_field(llm_in["api_key"])
                r.cfg.llm.api_key_value = val
                r.cfg.llm.api_key_cleared = val == ""
            if isinstance(asr_in.get("mode"), str) and asr_in["mode"].strip():
                r.cfg.asr.mode = asr_in["mode"].strip()
            if isinstance(asr_in.get("endpoint"), str) and asr_in["endpoint"].strip():
                r.cfg.asr.endpoint = asr_in["endpoint"].strip()
            if isinstance(asr_in.get("model"), str) and asr_in["model"].strip():
                r.cfg.asr.model = asr_in["model"].strip()
            if isinstance(asr_in.get("api_key"), str):
                val = asr_in["api_key"].strip()
                r.cfg.asr.api_key_value = val
                r.cfg.asr.api_key_cleared = val == ""
        if rt.cfg.asr.mode.strip().lower() == "local" and hasattr(rt.asr, "prewarm"):
            asyncio.create_task(_safe_prewarm(rt.asr))
        return await get_config(req)

    async def list_sessions(_req: Request) -> JSONResponse:
        return JSONResponse({"sessions": sessions.list_sessions(), "count": sessions.active_count()})

    async def delete_session(req: Request) -> JSONResponse:
        sid = req.path_params.get("session_id", "")
        removed = await sessions.delete(sid)
        return JSONResponse({"ok": True, "session_id": sid, "deleted": removed})

    async def context_stats(req: Request) -> JSONResponse:
        target = sessions.get(_extract_session_id(req))
        return JSONResponse(target.memory.stats())

    async def context_clear(req: Request) -> JSONResponse:
        body: dict[str, Any] = {}
        try:
            raw = await req.body()
            if raw:
                body = json.loads(raw)
        except Exception:
            body = {}
        target = sessions.get(_extract_session_id(req, body))
        target.memory.clear()
        target._initial_frame_recorded = False
        return JSONResponse({"ok": True, "session_id": target.session_id, "context": target.memory.stats()})

    async def history_tail(req: Request) -> PlainTextResponse:
        target = sessions.get(_extract_session_id(req))
        n = int(req.query_params.get("lines", "80"))
        return PlainTextResponse(target.history.read_tail(max_lines=n))

    async def input_frame(req: Request) -> JSONResponse:
        body = await req.json()
        target = sessions.get(_extract_session_id(req, body))
        raw_b64 = body.get("image_base64") or body.get("jpeg_base64")
        if not isinstance(raw_b64, str) or not raw_b64:
            return JSONResponse({"error": "missing image_base64"}, status_code=400)
        try:
            data = base64.b64decode(raw_b64)
        except Exception:
            return JSONResponse({"error": "invalid base64 image"}, status_code=400)
        frame = target.update_frame(
            data,
            int(body.get("width", 1280)),
            int(body.get("height", 720)),
            mime_type=str(body.get("mime_type", "image/jpeg")),
            label=str(body.get("label", "api_frame")),
        )
        return JSONResponse(
            {
                "ok": True,
                "session_id": target.session_id,
                "seq": frame.seq,
                "ts": frame.ts_str,
                "saved_path": frame.saved_path,
            }
        )

    async def input_text(req: Request) -> JSONResponse:
        body = await req.json()
        target = sessions.get(_extract_session_id(req, body))
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return JSONResponse({"error": "missing non-empty text"}, status_code=400)
        wait = bool(body.get("wait", True))
        if isinstance(body.get("image_base64"), str) and body["image_base64"]:
            target.update_frame(
                base64.b64decode(body["image_base64"]),
                int(body.get("width", 1280)),
                int(body.get("height", 720)),
                mime_type=str(body.get("mime_type", "image/jpeg")),
                label="inline_input",
            )
        result = await target.submit_text(text, source="text", wait=wait)
        if isinstance(result, dict):
            result.setdefault("session_id", target.session_id)
        return JSONResponse(result)

    async def input_audio(req: Request) -> JSONResponse:
        body = await req.json()
        target = sessions.get(_extract_session_id(req, body))
        pcm_b64 = body.get("pcm16_base64")
        flush = bool(body.get("flush", False))
        rate = int(body.get("sample_rate", target.cfg.vad.sample_rate))
        triggered: list[dict[str, Any]] = []
        if isinstance(pcm_b64, str) and pcm_b64:
            triggered.extend(await target.feed_audio_pcm(base64.b64decode(pcm_b64), sample_rate=rate))
        if flush:
            triggered.extend(await target.flush_audio(sample_rate=rate))
        return JSONResponse(
            {
                "ok": True,
                "session_id": target.session_id,
                "in_speech": target.vad.in_speech,
                "triggered": triggered,
            }
        )

    async def control_stop(req: Request) -> JSONResponse:
        body: dict[str, Any] = {}
        try:
            raw = await req.body()
            if raw:
                body = json.loads(raw)
        except Exception:
            body = {}
        target = sessions.get(_extract_session_id(req, body))
        await target.stop_current(reason="api_stop")
        return JSONResponse({"ok": True, "session_id": target.session_id, "status": target.status()})

    async def stream_ws(ws: WebSocket) -> None:
        await ws.accept()
        target = sessions.get(_extract_session_id(ws))
        q = target.subscribe()

        async def pump() -> None:
            try:
                while True:
                    ev = await q.get()
                    await ws.send_json(ev.to_dict())
            except asyncio.CancelledError:
                raise
            except Exception:
                return

        sender = asyncio.create_task(pump())
        try:
            await ws.send_json({"type": "hello", "data": target.status()})
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    await target.feed_audio_pcm(msg["bytes"])
                elif msg.get("text") is not None:
                    try:
                        payload = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        await ws.send_json({"type": "error", "data": {"message": "invalid JSON"}})
                        continue
                    kind = payload.get("type")
                    if kind == "text":
                        text = str(payload.get("text", "")).strip()
                        if text:
                            await target.submit_text(text, source="ws_text", wait=False)
                    elif kind == "frame":
                        raw = payload.get("image_base64")
                        if isinstance(raw, str) and raw:
                            target.update_frame(
                                base64.b64decode(raw),
                                int(payload.get("width", 1280)),
                                int(payload.get("height", 720)),
                                mime_type=str(payload.get("mime_type", "image/jpeg")),
                                label="ws_frame",
                            )
                    elif kind == "audio_flush":
                        await target.flush_audio(sample_rate=int(payload.get("sample_rate", target.cfg.vad.sample_rate)))
                    elif kind == "stop":
                        await target.stop_current(reason="ws_stop")
                    elif kind == "ping":
                        await ws.send_json({"type": "pong", "data": target.status()})
        except WebSocketDisconnect:
            pass
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            target.unsubscribe(q)

    async def skydive_session_ws(ws: WebSocket) -> None:
        session = SkydiveAppSession(ws, rt)
        sessions.register_app_session(session)
        try:
            await session.run()
        finally:
            sessions.unregister_app_session(session.session_id)

    async def console_page(_req: Request) -> HTMLResponse:
        return HTMLResponse(CONSOLE_HTML)

    async def get_device(req: Request) -> JSONResponse:
        cfg_a = rt.cfg.agent
        resolved = normalize_device_target(cfg_a.device_target)
        want_adb = (resolved == "android") or (req.query_params.get("scan_adb") in ("1", "true", "yes"))
        adb_devs = await asyncio.to_thread(list_android_devices, cfg_a.adb_path) if want_adb else []
        perms = await asyncio.to_thread(
            check_platform_permissions,
            target=resolved,
            adb_serial=cfg_a.adb_serial,
            adb_path=cfg_a.adb_path,
        )
        return JSONResponse({
            "configured_target": cfg_a.device_target,
            "resolved_target": resolved,
            "adb_serial": cfg_a.adb_serial,
            "adb_devices": adb_devs,
            "permissions": perms,
        })

    async def set_device(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except Exception:
            body = {}
        if "device_target" in body and isinstance(body["device_target"], str):
            val = body["device_target"].strip().lower()
            if val == "phone":
                val = "android"
            if val in ("auto", "macos", "windows", "android"):
                rt.cfg.agent.device_target = val
        if "adb_serial" in body and isinstance(body["adb_serial"], str):
            rt.cfg.agent.adb_serial = body["adb_serial"].strip()
        if not rt._custom_executor:
            rt.executor = rt._build_default_executor()
        # Propagate updated target/serial to all live app/console sessions
        for sess in list(sessions._app_sessions.values()):
            sess.runtime.cfg.agent.device_target = rt.cfg.agent.device_target
            sess.runtime.cfg.agent.adb_serial = rt.cfg.agent.adb_serial
            sess._local_watch_prev_gray = None
            if rt._resolved_target() == "android":
                sess.latest_app_frame = None
                sess._last_app_frame_at = 0.0
        return await get_device(req)

    async def device_screenshot(_req: Request) -> Response:
        # Serve live JPEG from the active device target (Phone via ADB, Windows, or macOS)
        for sess in list(sessions._app_sessions.values()):
            if sess._resolved_target() != "android" and sess.latest_app_frame is not None:
                return Response(sess.latest_app_frame.jpeg_bytes, media_type="image/jpeg")
        try:
            frame = await asyncio.to_thread(
                rt._capture_native_screen,
                max_edge=max(640, rt.cfg.agent.watch_max_edge),
                jpeg_quality=58,
                seq=0,
            )
            return Response(frame.jpeg_bytes, media_type="image/jpeg")
        except Exception:
            if rt.latest_frame is not None:
                return Response(rt.latest_frame.jpeg_bytes, media_type="image/jpeg")
            from PIL import Image
            import io

            im = Image.new("RGB", (640, 400), (18, 24, 38))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=60)
            return Response(buf.getvalue(), media_type="image/jpeg")

    async def shutdown_server(req: Request) -> JSONResponse:
        if not _is_loopback_request(req):
            return JSONResponse({"ok": False, "error": "loopback_only"}, status_code=403)
        try:
            body = await req.json()
            if not isinstance(body, dict):
                body = {}
        except Exception:
            body = {}
        exclude_sid = str(body.get("exclude_session") or "").strip()
        force = bool(body.get("force", False))
        other_app = [sid for sid in sessions._app_sessions if sid != exclude_sid]
        other_api = [sid for sid in sessions._sessions if sid != exclude_sid]
        if (other_app or other_api) and not force:
            return JSONResponse(
                {
                    "ok": False,
                    "reason": "other_active_sessions",
                    "active_app_sessions": len(other_app),
                    "active_api_sessions": len(other_api),
                },
                status_code=409,
            )

        hook = getattr(app.state, "shutdown_hook", None)
        if callable(hook):
            hook()
        else:
            def _terminate() -> None:
                try:
                    signal.raise_signal(signal.SIGINT)
                except Exception:
                    os._exit(0)

            asyncio.get_running_loop().call_later(0.08, _terminate)
        return JSONResponse({"ok": True, "shutting_down": True})

    app = Starlette(
        routes=[
            Route("/console", console_page, methods=["GET"]),
            Route("/phone", console_page, methods=["GET"]),
            Route("/health", health, methods=["GET"]),
            Route("/v1/shutdown", shutdown_server, methods=["POST"]),
            Route("/v1/device", get_device, methods=["GET"]),
            Route("/v1/device", set_device, methods=["POST"]),
            Route("/v1/device/screenshot.jpg", device_screenshot, methods=["GET"]),
            Route("/v1/config", get_config, methods=["GET"]),
            Route("/v1/config", update_config, methods=["POST"]),
            Route("/v1/siada/models", get_siada_models, methods=["GET"]),
            Route("/v1/sessions", list_sessions, methods=["GET"]),
            Route("/v1/sessions/{session_id}", delete_session, methods=["DELETE"]),
            Route("/v1/context", context_stats, methods=["GET"]),
            Route("/v1/context/clear", context_clear, methods=["POST"]),
            Route("/v1/history", history_tail, methods=["GET"]),
            Route("/v1/input/frame", input_frame, methods=["POST"]),
            Route("/v1/input/text", input_text, methods=["POST"]),
            Route("/v1/input/audio", input_audio, methods=["POST"]),
            Route("/v1/control/stop", control_stop, methods=["POST"]),
            WebSocketRoute("/v1/stream", stream_ws),
            WebSocketRoute("/v1/session", skydive_session_ws),
        ],
        lifespan=lifespan,
    )
    app.state.runtime = rt
    app.state.sessions = sessions
    return app
