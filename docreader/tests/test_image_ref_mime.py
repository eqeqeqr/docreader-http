"""Supported image formats retain their MIME types across HTTP responses."""

import unittest
import base64
import json
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from urllib.parse import unquote
from unittest.mock import patch
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image

from app.application import create_app
from app.config import Settings
from app.responses import image_info

SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">'
    b'<rect width="16" height="16" fill="red"/></svg>'
)


def _raster(format):
    output = BytesIO()
    Image.new("RGB", (8, 8), "red").save(output, format=format)
    return output.getvalue()


def _svg_archive():
    message = MIMEMultipart("related")
    html = MIMEText(
        '<html><body><p>SVG diagram</p><img src="cid:diagram"/></body></html>', "html"
    )
    message.attach(html)
    image = MIMEBase("image", "svg+xml")
    image.set_payload(SVG)
    encoders.encode_base64(image)
    image["Content-ID"] = "<diagram>"
    image["Content-Location"] = "https://example.test/diagram.svg"
    message.attach(image)
    return message.as_bytes()


class ImageRefMimeTests(unittest.TestCase):
    def read(self, name, file_type, content, stream):
        fmt = "multipart" if stream else "json"
        with patch("app.application.discover", return_value={}), TestClient(create_app(Settings(auth=False))) as client:
            response = client.post("/api/v1/parse/file?include_images=true&format=" + fmt,
                                   files={"file": (name, content)}, data={"file_type": file_type})
        self.assertEqual(response.status_code, 200)
        if stream:
            header = f"Content-Type: {response.headers['content-type']}\r\n\r\n".encode()
            head, image, end = BytesParser(policy=policy.default).parsebytes(header + response.content).iter_parts()
            meta = json.loads(head.get_payload(decode=True))["data"]
            self.assertTrue(json.loads(end.get_payload(decode=True))["success"])
            ref = SimpleNamespace(original_ref=unquote(image["X-Original-Ref"]),
                                  image_data=image.get_payload(decode=True), mime_type=image.get_content_type())
        else:
            meta = response.json()["data"]
            image, = meta["images"]
            ref = SimpleNamespace(**image, image_data=base64.b64decode(image["data"]))
        self.assertEqual(meta["image_count"], 1)
        self.assertIn(f"({ref.original_ref})", meta["markdown"])
        return ref

    def test_tiff_uploads_keep_their_type_and_bytes(self):
        payload = _raster("TIFF")
        for suffix in ("tiff", "TIFF"):
            for stream in (False, True):
                with self.subTest(suffix=suffix, stream=stream):
                    ref = self.read("scan." + suffix, "tiff", payload, stream)
                    self.assertEqual(ref.image_data, payload)
                    self.assertEqual(ref.mime_type, "image/tiff")

    def test_svg_archives_keep_their_type_and_bytes(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                ref = self.read("diagram.mhtml", "mhtml", _svg_archive(), stream)
                self.assertEqual(ref.image_data, SVG)
                self.assertEqual(ref.mime_type, "image/svg+xml")

    def test_existing_png_metadata_is_unchanged(self):
        payload = _raster("PNG")
        for stream in (False, True):
            with self.subTest(stream=stream):
                ref = self.read("diagram.png", "png", payload, stream)
                self.assertEqual(ref.mime_type, "image/png")
                self.assertEqual(ref.image_data, payload)

    def test_raw_streamed_image_builder_uses_the_same_mime_mapping(self):
        for name, mime in (
            ("scan.tif", "image/tiff"),
            ("diagram.svg", "image/svg+xml"),
        ):
            with self.subTest(name=name):
                ref = image_info("images/" + name, {}, None)
                self.assertEqual(ref["filename"], name)
                self.assertEqual(ref["mime_type"], mime)

    def test_unknown_reference_suffix_keeps_the_binary_fallback(self):
        self.assertEqual(
            image_info("images/data.unknown", {}, None)["mime_type"],
            "application/octet-stream",
        )


if __name__ == "__main__":
    unittest.main()
