import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import PureWindowsPath
import re
import secrets
from typing import Annotated
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Security, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from docreader.config import CONFIG
from docreader.preprocess import MAX_IMAGE_BYTES, PreprocessLimits, PreprocessRunner
from docreader.utils.request import request_id_context
from scripts.environment import discover
from . import __version__, service
from .executor import Workers

logger = logging.getLogger("uvicorn.error")
OutputQuery = Annotated[service.Output, Query()]
FileInput = Annotated[UploadFile, File()]
RESULT_FORMATS = {200: {"content": {"application/zip": {}, "multipart/mixed": {}}}}


def failure(status, message, request_id):
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    return JSONResponse(dict(code=status, message=message, data=None, request_id=request_id),
                        status_code=status, headers=headers)


class RequestGuard:
    """Check authentication before parsing the multipart body. Count chunked uploads too."""

    def __init__(self, app, settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        rid = headers.get("x-request-id", "")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", rid):
            rid = uuid.uuid4().hex
        state = scope.setdefault("state", {})
        state["request_id"] = rid
        limit = (self.settings.file_mb + 1) << 20
        size = 0

        async def limited():
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > limit:
                state["too_large"] = True
                # Starlette closes temporary uploads for multipart exceptions.
                if headers.get("content-type", "").lower().startswith("multipart/"):
                    raise MultiPartException("请求体过大")
                raise HTTPException(413, "请求体过大")
            return message

        async def respond(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Request-ID"] = rid
            await send(message)

        with request_id_context(rid):
            if self.settings.auth and scope["path"].startswith("/api/"):
                scheme, _, token = headers.get("authorization", "").partition(" ")
                expected = self.settings.api_key.get_secret_value()
                if scheme.lower() != "bearer" or not secrets.compare_digest(token.encode(), expected.encode()):
                    return await failure(401, "缺少或无效的 API Key", rid)(scope, receive, respond)
            length = headers.get("content-length", "0")
            if not re.fullmatch(r"\d{1,19}", length, re.ASCII):
                return await failure(400, "无效的 Content-Length", rid)(scope, receive, respond)
            if int(length) > limit:
                return await failure(413, "请求体过大", rid)(scope, receive, respond)
            await self.app(scope, limited, respond)


async def read_upload(file, limit):
    if file.size is not None and file.size > limit:
        raise HTTPException(413, "上传文件超过大小限制")
    data = await file.read(limit + 1)
    await file.close()
    if not data:
        raise HTTPException(400, "文件为空")
    if len(data) > limit:
        raise HTTPException(413, "上传文件超过大小限制")
    return data


def create_app(settings):
    @asynccontextmanager
    async def lifespan(app):
        state = app.state
        state.settings = settings
        state.issues = await asyncio.to_thread(discover)
        for key, reason in state.issues.items():
            logger.warning("[%s] %s", key, reason)
        if state.issues:
            logger.warning("degraded：uv run --no-project python scripts/install_dependencies.py")
            logger.warning("复检：uv run --no-sync python scripts/check_dependencies.py --strict")
        state.workers = Workers(settings.workers, settings.timeout)
        state.preprocessors = Workers(CONFIG.preprocess_max_workers + 1, settings.timeout)
        state.runner = PreprocessRunner(PreprocessLimits.from_config(CONFIG))
        try:
            yield
        finally:
            await asyncio.to_thread(state.runner.close)
            await asyncio.to_thread(state.preprocessors.close)
            await asyncio.to_thread(state.workers.close)

    app = FastAPI(title="DocReader HTTP", version=__version__, lifespan=lifespan,
                  openapi_url="/openapi.json" if settings.docs else None, redoc_url=None)
    app.add_middleware(RequestGuard, settings=settings)
    auth = [Security(HTTPBearer(auto_error=False))] if settings.auth else []

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        if getattr(request.state, "too_large", False):
            return failure(413, "请求体过大", request.state.request_id)
        return failure(exc.status_code, exc.detail, request.state.request_id)

    @app.exception_handler(RequestValidationError)
    async def input_error(request, exc):
        errors = [".".join(map(str, e["loc"])) + ": " + e["msg"] for e in exc.errors()]
        return failure(422, "; ".join(errors), request.state.request_id)

    @app.get("/health")
    async def health():
        return {"status": "degraded" if app.state.issues else "ok"}

    @app.get("/api/v1/info", dependencies=auth)
    async def info(request: Request):
        import os
        return service.envelope(request, {
            "version": __version__, "build": os.getenv("DOCREADER_BUILD", "local"),
            "capabilities": ["file", "url", "image_preprocess", "json", "zip", "multipart"],
            "limitations": app.state.issues,
        })

    @app.get("/api/v1/engines", dependencies=auth)
    def engines(request: Request):
        return service.envelope(request, service.engines(app.state.issues))

    @app.post("/api/v1/engines/check", dependencies=auth)
    def check(request: Request, body: service.EngineCheck):
        overrides = body.config_overrides.model_dump(exclude_none=True)
        return service.envelope(request, service.engines(app.state.issues, overrides))

    @app.post("/api/v1/parse/file", dependencies=auth, responses=RESULT_FORMATS)
    async def parse_file(request: Request, file: FileInput, output: OutputQuery,
                         file_type: str = Form(""), engine: str = Form("auto"),
                         engine_options: str = Form("{}")):
        """上传一个文件。engine_options 示例：{"pdf_force_scanned":true}。"""
        name = PureWindowsPath(file.filename or "").name
        if not name or name.endswith((".", " ")) or PureWindowsPath(name).is_reserved() or re.search(r'[:\x00-\x1f]', name):
            raise HTTPException(400, "文件名无效")
        content = await read_upload(file, settings.file_mb << 20)
        return await service.deliver(request, output, lambda: service.file_stream(
            name, content, file_type, engine, engine_options, app.state.issues))

    @app.post("/api/v1/parse/url", dependencies=auth, responses=RESULT_FORMATS)
    async def parse_url(request: Request, page: service.WebInput, output: OutputQuery):
        return await service.deliver(request, output, lambda: service.web_stream(page, app.state.issues))

    @app.post("/api/v1/image/preprocess", dependencies=auth)
    async def preprocess(request: Request, file: FileInput):
        if "preprocess" in app.state.issues:
            raise HTTPException(503, app.state.issues["preprocess"])
        content = await read_upload(file, min(settings.file_mb << 20, MAX_IMAGE_BYTES))
        return await app.state.preprocessors.execute(
            request, lambda job: service.preprocess(job, request, content))

    return app
