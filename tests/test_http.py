import asyncio
import base64
import io
import json
from pathlib import Path
import threading
from unittest.mock import patch
from zipfile import ZipFile

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.application import create_app
from app.config import Settings
from app.responses import zip_path
from docreader.models.document import Document
from docreader.parser.stream import ParsedDocumentStream, StreamedImage
from docreader.tests.test_pdf_image_sources import mixed_image_pdf

FILE = "/api/v1/parse/file"


@pytest.fixture
def client():
    with patch("app.application.discover", return_value={}), \
            TestClient(create_app(Settings(auth=False, file_mb=1, image_mb=1))) as c:
        yield c


def test_auth_before_body_and_no_secret_in_errors():
    with pytest.raises(ValueError):
        Settings(auth=False, host="0.0.0.0")
    with patch("app.application.discover", return_value={"java": "Java 11+"}), \
            TestClient(create_app(Settings(api_key="test-key", docs=False))) as c:
        assert c.get("/health").json() == {"status": "degraded"}
        assert c.get("/docs").status_code == 404
        denied = c.post(FILE, headers={"Authorization": "Bearer wrong", "X-Request-ID": "123"})
        assert denied.status_code == 401 and "test-key" not in denied.text
        assert denied.json()["request_id"] == denied.headers["x-request-id"] == "123"
        c.headers["Authorization"] = "Bearer test-key"
        engines = c.get("/api/v1/engines").json()["data"]["engines"]
        assert not next(item for item in engines if item["name"] == "opendataloader")["available"]
        assert c.post(FILE, files={"file": ("a.pdf", b"test")}, data={"engine": "opendataloader"}).status_code == 503
        assert c.post("/api/v1/engines/check", json={"config_overrides": {"odl_hybrid": "off"}}).is_success


def test_markdown_and_flags(client):
    r = client.post(FILE + "?include_metadata=false&include_source_blocks=false",
                    files={"file": ("示例.md", "# 中文\n\n500万元".encode())})
    assert r.is_success and r.json()["request_id"] == r.headers["x-request-id"]
    data = r.json()["data"]
    assert "500万元" in data["markdown"] and "metadata" not in data and "source_blocks" not in data
    assert client.get("/docs").is_success and FILE in client.get("/openapi.json").json()["paths"]


def test_excel_overrides_keep_sheet_coordinates(client):
    from docreader.tests.test_xlsx_percent_format import _workbook_without_merges

    files = {"file": ("data.xlsx", _workbook_without_merges())}
    options = {"engine_options": '{"xlsx_first_row_as_header":true,"xlsx_percent_as_text":true}'}
    data = client.post(FILE, files=files, data=options).json()["data"]
    assert data["markdown"].strip() == "项目: 占比,值: 25%"
    assert data["source_blocks"][0]["locator"]["row_start"] == 2
    assert client.post(FILE, files=files, data={**options, "engine": "markitdown"}).status_code == 400


def test_mhtml_image_extraction_is_separate_from_delivery(client):
    sample = Path(__file__).resolve().parents[1] / "docreader/tests/fixtures/titled-image.mhtml"
    files = {"file": (sample.name, sample.read_bytes())}
    assert client.post(FILE, files=files).json()["data"]["image_count"] == 1
    r = client.post(FILE + "?include_images=true", files=files, data={"engine_options": '{"extract_images":false}'})
    assert r.json()["data"]["images"] == [] and r.json()["data"]["image_count"] == 0


def test_pdf_text_skips_rendering_and_zip_matches_json(client):
    files = {"file": ("mixed.pdf", mixed_image_pdf())}
    with patch("docreader.parser.pdf_parser._render_page_to_jpeg", side_effect=AssertionError) as render:
        lite = client.post(FILE, files=files).json()["data"]
        render.assert_not_called()
    assert lite["warnings"] and all("data" not in item for item in lite["images"])
    assert {i["source_type"] for i in lite["images"]} == {"pdf_text_layer", "scanned_pdf"}
    full = client.post(FILE + "?include_images=true", files=files).json()["data"]
    result = client.post(FILE + "?format=zip", files=files)
    assert result.headers["content-type"] == "application/zip"
    with ZipFile(io.BytesIO(result.content)) as archive:
        assert archive.read("document.md").decode() == lite["markdown"] == full["markdown"]
        assert json.loads(archive.read("metadata.json")) == full["metadata"]
        blocks = json.loads(archive.read("source_blocks.json"))
        assert blocks == lite["source_blocks"] == full["source_blocks"]
        assert len(blocks[0]["locator"]["bbox"]) == 4
        images = json.loads(archive.read("manifest.json"))["data"]["images"]
        assert len(images) == len(full["images"]) == 2
        for info, raw in zip(images, full["images"]):
            assert info["original_ref"] in full["markdown"]
            assert archive.read(info["path"]) == base64.b64decode(raw["data"])


def test_upload_caps_and_parameters(client):
    assert client.post(FILE, files={"file": ("a.md", b"x" * (1 << 20))}).is_success
    for name, content, fields, status in (
        ("a.md", b"", {}, 400),
        ("a.md", b"x" * ((1 << 20) + 1), {}, 413),
        ("a.bad", b"text", {}, 415),
        ("a.md", b"abc", {"engine": "unknown"}, 400),
        ("a.md", b"abc", {"engine_options": '{"pdf_force_scanned":true}'}, 400),
        ("a.pdf", b"abc", {"engine_options": '{"bogus":123}'}, 400),
        ("a.md", b"abc", {"engine": "opendataloader"}, 415),
    ):
        r = client.post(FILE, files={"file": (name, content)}, data=fields)
        assert r.status_code == status and r.json()["code"] == status and r.json()["data"] is None
    r = client.post(FILE, content=iter([b"a" * (1 << 20)] * 3),
                    headers={"Content-Type": "multipart/form-data; boundary=abc"})
    assert r.status_code == 413


def test_images_not_silently_lost(client):
    files = {"file": ("a.md", b"text")}
    with patch("app.service.file_stream", side_effect=lambda *_: (
            ParsedDocumentStream(Document(content="text"), 1), {"engine": "builtin"})):
        for fmt in ("json", "zip"):
            assert client.post(FILE + "?format=" + fmt, files=files).status_code == 422
        assert b'"success": false' in client.post(FILE + "?format=multipart", files=files).content
    doc = Document(content="text", images={"a.png": base64.b64encode(b"x" * ((1 << 20) + 1)).decode()})
    with patch("app.service.file_stream", return_value=(ParsedDocumentStream(doc, 1), {"engine": "builtin"})):
        assert client.post(FILE + "?include_images=true", files=files).status_code == 413


def test_zip_paths():
    from fastapi import HTTPException
    used = set()
    for path in ("../file.png", "C:/a", "a\\b", "/tmp/a", "images/NUL.png"):
        with pytest.raises(HTTPException):
            zip_path(path, used)
    assert zip_path("a.png", used) == "images/a.png"
    assert zip_path("images/A.png", used) == "images/A-2.png"


def test_timeout_keeps_worker_until_parser_exits():
    release, closed = threading.Event(), threading.Event()

    def parse(*args):
        release.wait(3)
        return ParsedDocumentStream(Document(content="x"), 0, _cleanup=closed.set), {"engine": "builtin"}

    files = {"file": ("slow.md", b"x")}
    with patch("app.application.discover", return_value={}), \
            TestClient(create_app(Settings(auth=False, workers=1, timeout=0.25))) as c, \
            patch("app.service.file_stream", side_effect=parse):
        try:
            assert c.post(FILE, files=files).status_code == 504
            assert c.post(FILE, files=files).status_code == 429
        finally:
            release.set()
        assert closed.wait(2)


def test_multipart_disconnect_closes_lazy_images(monkeypatch):
    closed = threading.Event()
    rendered = []

    def images():
        for page in range(100):
            rendered.append(page)
            yield StreamedImage(f"images/{page}.jpg", b"page")

    def parse(*args):
        return ParsedDocumentStream(Document(content="scanned"), 100, images(), closed.set), {"engine": "builtin"}

    async def disconnect_after_meta():
        app = create_app(Settings(auth=False, workers=1, timeout=10))
        body = (b'--test\r\nContent-Disposition: form-data; name="file"; filename="input.pdf"\r\n'
                b'Content-Type: application/pdf\r\n\r\nsample\r\n--test--\r\n')
        incoming = asyncio.Queue()
        await incoming.put({"type": "http.request", "body": body, "more_body": False})
        sent = []

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])
                await incoming.put({"type": "http.disconnect"})
                await asyncio.Event().wait()  # A stalled client cannot drain the queue.

        scope = {"type": "http", "method": "POST", "path": FILE, "query_string": b"format=multipart",
                 "headers": [(b"content-type", b"multipart/form-data; boundary=test")],
                 "asgi": {"version": "3.0", "spec_version": "2.3"}}
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(app(scope, incoming.get, send), timeout=3)
            assert len(sent) == 1 and b'"type": "meta"' in sent[0]
            assert await asyncio.to_thread(closed.wait, 2)
            assert len(rendered) <= 1

    monkeypatch.setattr("app.application.discover", lambda: {})
    monkeypatch.setattr("app.service.file_stream", parse)
    asyncio.run(disconnect_after_meta())


def test_degraded_engines_preserve_local_files():
    issues = {"webkit": "WebKit unavailable", "markitdown": "MarkItDown unavailable"}
    with patch("app.application.discover", return_value=issues), \
            TestClient(create_app(Settings(auth=False))) as c, \
            patch("app.service.is_ssrf_safe_url", return_value=(True, "")):
        assert c.post("/api/v1/parse/url", json={"url": "https://example.com"}).status_code == 503
        assert c.post(FILE, files={"file": ("a.csv", b"a,b")}).status_code == 503
        assert c.post(FILE, files={"file": ("a.md", b"local")}).is_success


def test_image_preprocess_fallback(client):
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(buf, format="PNG")
    from docreader.preprocess import PreprocessLimits
    client.app.state.runner.limits = PreprocessLimits(max_pixels=100)
    r = client.post("/api/v1/image/preprocess", files={"file": ("x.png", buf.getvalue())})
    assert r.json()["data"]["fallback_needed"] and r.json()["data"]["status"] == "image_too_large"
