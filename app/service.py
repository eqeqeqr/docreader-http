import base64
from typing import Literal
from urllib.parse import urlsplit
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from docreader.parser import Parser, registry
from docreader.parser.parser import detect_effective_file_type
from docreader.parser.markitdown_parser import MarkitdownParser
from docreader.parser.pptx_media import markdown_needs_pptx_media_attach
from docreader.parser.registry import _DEFAULT_ENGINE_BY_TYPE
from docreader.parser.stream import ParsedDocumentStream
from docreader.parser.web_parser import WebParseError
from docreader.source_wire import source_blocks
from docreader.utils.request_memory import track_request_size
from docreader.utils.ssrf import is_ssrf_safe_url
from .responses import encode, image_items, json_body, multipart_body, zip_body


class Output(BaseModel):
    format: Literal["json", "zip", "multipart"] = "json"
    include_images: bool | None = None
    include_metadata: bool = True
    include_source_blocks: bool = True


class WebInput(BaseModel):
    url: str = Field(min_length=1, max_length=8192)
    title: str = Field(default="", max_length=1024)


class EngineOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pdf_force_scanned: bool | None = None
    xlsx_first_row_as_header: bool | None = None
    xlsx_percent_as_text: bool | None = None
    extract_images: bool | None = None
    odl_hybrid: str | None = None
    odl_hybrid_url: str | None = None
    odl_hybrid_mode: str | None = None
    odl_hybrid_fallback: bool | None = None
    odl_markdown_with_html: bool | None = None


class EngineCheck(BaseModel):
    config_overrides: EngineOptions = Field(default_factory=EngineOptions)


def engines(issues, options=None):
    items = registry.list_engines(overrides=options)
    for item in items:
        reason = issues.get(item["name"])
        if item["name"] == "opendataloader":
            reason = issues.get("java") or reason
        if reason:
            item.update(available=False, unavailable_reason=reason)
    return {"engines": items, "limitations": issues}


def file_stream(name, content, file_type, engine, options, issues):
    track_request_size(len(content))
    ext = detect_effective_file_type(file_type or name.rpartition(".")[2], content)
    selected = _DEFAULT_ENGINE_BY_TYPE.get(ext, "builtin") if engine == "auto" else engine
    try:
        overrides = EngineOptions.model_validate_json(options).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise HTTPException(400, "engine_options 必须是有效且受支持的 JSON 对象") from exc
    if any(not ((k == "pdf_force_scanned" and ext == "pdf" and selected == "builtin")
                or (k.startswith("xlsx_") and ext in {"xlsx", "xls", "et"} and selected == "builtin")
                or (k == "extract_images" and ext in {"epub", "mhtml"} and selected == "builtin")
                or (k.startswith("odl_") and selected == "opendataloader")) for k in overrides):
        raise HTTPException(400, "参数不适用于所选解析引擎")
    if selected not in registry.get_engine_names():
        raise HTTPException(400, "未知解析引擎")
    if selected == "opendataloader":
        if ext != "pdf":
            raise HTTPException(415, "OpenDataLoader 仅支持 PDF")
        reason = issues.get("java") or issues.get("opendataloader")
        if reason:
            raise HTTPException(503, reason)
        from docreader.parser.opendataloader_parser import opendataloader_available
        ok, _ = opendataloader_available(overrides, quick=True)
        if not ok:
            raise HTTPException(503, "OpenDataLoader 不可用，请检查引擎配置")
    if engine == "builtin" and ext == "csv":
        raise HTTPException(415, "CSV 仅支持 MarkItDown")
    try:
        parser_class = registry.get_parser_class(selected, ext)
    except ValueError as exc:
        raise HTTPException(415, "不支持的文件格式") from exc
    if selected == "markitdown" and parser_class is not MarkitdownParser:
        raise HTTPException(415, "MarkItDown 不支持该格式")
    if parser_class is MarkitdownParser:
        selected = "markitdown"
        if selected in issues:
            raise HTTPException(503, issues[selected])
    if selected == "builtin" and ext == "pdf" and "pdfium" in issues:
        raise HTTPException(503, issues["pdfium"])
    if ext in {"doc", "wps", "ppt", "dps", "pptx"} and content.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        if "sandbox" in issues:
            raise HTTPException(503, issues["sandbox"])
        if "office" in issues and (selected == "markitdown" or "antiword" in issues):
            raise HTTPException(503, issues["office"])
    details = dict(file_name=name, file_type=ext, file_size=len(content), engine=selected)
    stream = Parser().parse_file_stream(name, ext, content, selected, overrides)
    return stream, details


def web_stream(page, issues):
    try:
        target = urlsplit(page.url)
        valid = target.scheme in ("https", "http") and target.hostname and is_ssrf_safe_url(page.url)[0]
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(403, "网页地址不允许访问")
    if "webkit" in issues:
        raise HTTPException(503, issues["webkit"])
    try:
        doc = Parser().parse_url(page.url, page.title)
    except WebParseError as exc:
        raise HTTPException(502, "无法获取网页正文") from exc
    return ParsedDocumentStream(doc, len(doc.images)), dict(
        url=page.url, title=doc.metadata.get("title") or page.title, engine="web"
    )


def envelope(request, data):
    return {"request_id": request.state.request_id, "code": 0, "message": "success", "data": data}


def preprocess(job, request, content):
    response = request.app.state.runner.run(content, job)
    data = {key: getattr(response, key) for key in (
        "fallback_needed", "theta", "residual", "flip", "n_boxes", "n_kept", "status"
    )}
    data["image"] = base64.b64encode(response.image).decode() if response.image else None
    data["mime_type"] = "image/jpeg" if response.image else None
    yield encode(envelope(request, data))


async def deliver(request, output, parse):
    boundary = uuid.uuid4().hex
    headers = {}
    media = "application/json"
    if output.format == "zip":
        headers["Content-Disposition"] = 'attachment; filename="result.zip"'
        media = "application/zip"
    elif output.format == "multipart":
        media = f"multipart/mixed; boundary={boundary}"
    include = output.include_images if output.include_images is not None else output.format != "json"

    def generate(job):
        stream, details = parse()
        with stream:
            if not job.is_active() or not job.time_remaining():
                return
            doc = stream.document
            if not doc.content:
                raise HTTPException(422, "未解析到文档内容")
            warnings = []
            if doc.metadata.get("fallback") == "antiword":
                warnings.append("已使用 Antiword 备用路径，仅提取 DOC 纯文本")
            if details["engine"] == "opendataloader" and doc.metadata.get("image_source_type") == "scanned_pdf":
                warnings.append("OpenDataLoader 正文不足，已回退到扫描页图片")
            if doc.metadata.get("odl_content_truncated"):
                warnings.append("OpenDataLoader 正文已按配置上限截断")
            if skipped := doc.metadata.get("odl_images_skipped"):
                warnings.append(f"OpenDataLoader 已按大小、数量或正文长度限制跳过 {skipped} 张图片")
            if details.get("file_type") in ("doc", "docx", "wps") and "markitdown" in request.app.state.issues:
                warnings.append(request.app.state.issues["markitdown"])
            if not include and stream.image_count:
                warnings.append("仅返回图片引用；获取图片请使用 include_images=true、ZIP 或 Multipart")
            if details.get("file_type") in ("ppt", "pptx", "dps"):
                if markdown_needs_pptx_media_attach(doc.content):
                    warnings.append("部分幻灯片图片未能提取，已保留原始引用")
                warnings.extend(request.app.state.issues[k] for k in ("wmf", "svg", "sandbox")
                                if k in request.app.state.issues)
            data = dict(**details, markdown=doc.content, images=[], warnings=warnings,
                        image_count=stream.image_count)
            if output.include_metadata:
                data["metadata"] = doc.metadata
            if output.include_source_blocks:
                data["source_blocks"] = source_blocks(doc)
            result = envelope(request, data)
            images = job.until_stopped(image_items(stream, include))
            if output.format == "json":
                yield from json_body(result, images, request.app.state.settings.image_mb << 20)
            elif output.format == "zip":
                yield from zip_body(result, images)
            else:
                yield from multipart_body(result, images, boundary, stream.image_count, include)

    return await request.app.state.workers.execute(request, generate, media, headers)
