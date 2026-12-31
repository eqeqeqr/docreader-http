"""Encode one ParsedDocumentStream. Keep image bytes out of the metadata frame."""

import base64
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import tempfile
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from fastapi import HTTPException


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8", "replace")


def image_info(ref, sources, default):
    path = PurePosixPath(ref)
    mime = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
        ".tif": "image/tiff", ".tiff": "image/tiff", ".svg": "image/svg+xml",
    }.get(path.suffix.lower(), "application/octet-stream")
    return dict(original_ref=ref, filename=path.name, mime_type=mime,
                source_type=sources.get(ref, default))


def image_items(stream, include):
    doc = stream.document
    sources = doc.metadata.get("image_source_types", {})
    if isinstance(sources, str):
        sources = json.loads(sources)
    default = doc.metadata.get("image_source_type")
    for ref in list(doc.images):
        value = doc.images.pop(ref)
        yield image_info(ref, sources, default), base64.b64decode(value) if include else None
    if not include and stream.pending_refs:
        for ref in stream.pending_refs:
            yield image_info(ref, sources, default), None
    else:
        for item in stream.images:
            yield image_info(item.ref_path, sources, default), item.image_data if include else None


def verify_images(data):
    if data["image_count"] is not None and len(data["images"]) != data["image_count"]:
        raise HTTPException(422, "图片生成不完整")


def json_body(result, images, image_limit):
    size = 0
    for info, raw in images:
        if raw is not None:
            size += len(raw)
            if size > image_limit:
                raise HTTPException(413, "JSON 图片总量超限，请使用 format=zip 或 multipart")
            info["data"] = base64.b64encode(raw).decode("ascii")
        result["data"]["images"].append(info)
    verify_images(result["data"])
    yield encode(result)


def zip_path(ref, used):
    path = PurePosixPath(ref)
    # Never write an absolute path, device name, ADS or ambiguous Windows path.
    if (path.is_absolute() or ".." in path.parts or not path.name
            or any(re.search(r'[\\:*?"<>|\x00-\x1f]|[. ]$', part)
                   or PureWindowsPath(part).is_reserved() for part in path.parts)):
        raise HTTPException(422, "不安全的图片相对路径")
    name = str(path if path.parts[0] == "images" else "images" / path)
    original = PurePosixPath(name)
    index = 1
    while name.casefold() in used:
        index += 1
        name = str(original.with_stem(f"{original.stem}-{index}"))
    used.add(name.casefold())
    return name


def zip_body(result, images):
    data = result["data"]
    with tempfile.SpooledTemporaryFile(max_size=4 << 20) as output:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("document.md", data.pop("markdown").encode("utf-8", "replace"))
            for key in ("metadata", "source_blocks"):
                if key in data:
                    archive.writestr(f"{key}.json", encode(data.pop(key)))
            used = set()
            for info, raw in images:
                if raw is not None:
                    info["path"] = zip_path(info["original_ref"], used)
                    archive.writestr(info["path"], raw, compress_type=ZIP_STORED)
                data["images"].append(info)
            verify_images(data)
            archive.writestr("manifest.json", encode(result))
        output.seek(0)
        while chunk := output.read(256 << 10):
            yield chunk


def multipart_body(result, images, boundary, expected, include):
    """MIME framing, with ASCII-safe image headers and an explicit terminal record."""
    separator = f"--{boundary}\r\n".encode()

    def record(payload):
        return separator + b"Content-Type: application/json\r\n\r\n" + encode(payload) + b"\r\n"

    if not include:
        result["data"]["images"] = [info for info, _ in images]
        verify_images(result["data"])
    yield record({"type": "meta", **result})
    sent = 0
    if include:
        for info, raw in images:
            sent += 1
            headers = (
                f"Content-Type: {info['mime_type']}\r\n"
                f"Content-ID: <image-{sent}>\r\n"
                f"Content-Length: {len(raw)}\r\n"
                f"X-Original-Ref: {quote(info['original_ref'])}\r\n"
                f"X-Source-Type: {quote(info['source_type'] or '')}\r\n"
                f"Content-Disposition: attachment; filename*=UTF-8''{quote(info['filename'])}\r\n\r\n"
            )
            yield separator + headers.encode("ascii")
            yield raw
            yield b"\r\n"
    ok = not include or expected is None or sent == expected
    yield record({"type": "complete", "success": ok, "image_count": sent})
    yield f"--{boundary}--\r\n".encode()
