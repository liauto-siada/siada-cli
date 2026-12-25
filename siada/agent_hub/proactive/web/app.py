"""Static web hosting and the boundary for future V3 business routes."""

import os
from pathlib import Path, PurePosixPath
from typing import Callable

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from siada.services.proactive.models import CAPTURE_IMAGE_BYTES

MAX_REQUEST_BYTES = 524288
JOURNAL_IMAGE_CREATE_PATH = "/api/entries/with-images"
MAX_JOURNAL_IMAGE_REQUEST_BYTES = 90 * 1024 * 1024
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'none'"
    ),
}


class PublicFiles(StaticFiles):
    """Expose browser assets, excluding hidden files and private trees."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        raw_path = scope.get("path", "")
        posix_path = path.replace(os.sep, "/") if os.sep != "/" else path
        parts = PurePosixPath(posix_path).parts
        if posix_path not in {"", "."} and (
            "\\" in raw_path
            or "\\" in posix_path
            or any(part.startswith(".") for part in parts)
            or (len(parts) > 1 and parts[0] not in {"assets", "protocol", "datasets"})
            or (posix_path not in {".", ""} and Path(posix_path).suffix.lower() not in {
                ".html", ".js", ".css", ".svg", ".png", ".jpg", ".jpeg", ".webp",
                ".ico", ".json", ".woff", ".woff2",
            })
        ):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


class LocalRequestBoundary:
    """Enforce listener identity, same-origin writes and bounded input."""

    def __init__(self, app: ASGIApp, port: int) -> None:
        self.app = app
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            self.hosts.update({"127.0.0.1", "localhost"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def secured_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                policy = SECURITY_HEADERS
                if scope.get("path", "").startswith("/api/interactive-pages/"):
                    from siada.services.proactive.interactive_pages import PAGE_CSP
                    policy = {**SECURITY_HEADERS, "Content-Security-Policy": PAGE_CSP}
                elif scope.get("path") == "/api/acp/file-preview":
                    from siada_ui.acp_host import ARTIFACT_PREVIEW_CSP
                    policy = {**SECURITY_HEADERS, "Content-Security-Policy": ARTIFACT_PREVIEW_CSP}
                names = {key.lower().encode() for key in policy}
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in names]
                headers.extend((k.lower().encode(), v.encode()) for k, v in policy.items())
                message = {**message, "headers": headers}
            await send(message)

        async def reject(status: int, code: str, message: str) -> None:
            await JSONResponse(
                {"code": code, "message": message}, status_code=status,
            )(scope, receive, secured_send)

        headers: dict[bytes, list[str]] = {}
        for name, value in scope["headers"]:
            headers.setdefault(name.lower(), []).append(value.decode("latin-1"))
        hosts = headers.get(b"host", [])
        if len(hosts) != 1 or hosts[0] not in self.hosts:
            await reject(403, "invalid_host", "Request host does not identify this local service.")
            return

        write = scope["method"] not in {"GET", "HEAD", "OPTIONS"}
        image_post = scope["method"] == "POST" and scope["path"] == JOURNAL_IMAGE_CREATE_PATH
        multipart = False
        if write:
            if headers.get(b"origin") != [f"http://{hosts[0]}"]:
                await reject(403, "invalid_origin", "Writes require the page's origin.")
                return
            content_types = headers.get(b"content-type", [])
            media_type = content_types[0].split(";")[0].strip().lower() if len(content_types) == 1 else None
            multipart = image_post and media_type == "multipart/form-data"
            if not multipart and media_type != "application/json":
                await reject(415, "invalid_content_type", "Writes require application/json.")
                return

        body_limit = MAX_JOURNAL_IMAGE_REQUEST_BYTES if image_post else MAX_REQUEST_BYTES
        if multipart:
            body_limit = CAPTURE_IMAGE_BYTES + 1024**2
        lengths = headers.get(b"content-length", [])
        if lengths:
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                await reject(400, "invalid_content_length", "Invalid request length.")
                return
            length = lengths[0].lstrip("0") or "0"
            if len(length) > len(str(body_limit)) or int(length) > body_limit:
                await reject(413, "request_too_large", "Request exceeds the input size limit.")
                return

        if multipart:
            # Stream into Starlette's spooled file parser instead of buffering the whole upload twice.
            received = 0

            async def bounded_receive() -> Message:
                nonlocal received
                message = await receive()
                received += len(message.get("body", b""))
                if received > body_limit:
                    raise HTTPException(413, "Request exceeds the input size limit.")
                return message

            await self.app(scope, bounded_receive, secured_send)
        elif write:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > body_limit:
                    await reject(413, "request_too_large", "Request exceeds the input size limit.")
                    return
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
            delivered = False

            async def replay() -> Message:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await receive()

            await self.app(scope, replay, secured_send)
        else:
            await self.app(scope, receive, secured_send)


def create_app(
    public_dir: Path,
    port: int,
    get_status: Callable[[], dict],
    configure_routes: Callable[[FastAPI], None] | None = None,
) -> FastAPI:
    """Host public resources and report unavailable business capabilities."""
    public_dir = public_dir.resolve(strict=True)
    if not (public_dir / "index.html").is_file():
        raise FileNotFoundError("The web resource directory has no index.html")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(LocalRequestBoundary, port=port)

    @app.get("/api/status")
    async def status() -> dict:
        return get_status()

    if configure_routes is not None:
        configure_routes(app)

    @app.api_route("/api/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
    @app.api_route("/api", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
    async def unavailable(path: str = "") -> JSONResponse:
        return JSONResponse(
            {
                "code": "business_services_unavailable",
                "message": "V3 business services are not connected.",
            },
            status_code=503,
        )

    app.mount("/", PublicFiles(directory=str(public_dir), html=True), name="web")
    return app