"""Per-image source identity across actual PDF parsing and HTTP serialization."""

import base64
import hashlib
import io
import json
import unittest
from email import policy
from email.parser import BytesParser
from urllib.parse import unquote
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader, PdfWriter

from app.application import create_app
from app.config import Settings
from docreader.tests.test_docreader_stream import _scanned_pdf
from docreader.tests.test_pdf_embedded_images import _build_smask_pdf
from docreader.tests.test_source_locator_pdf import pdf_fixture


def mixed_image_pdf(include_scan=True):
    native = PdfReader(io.BytesIO(pdf_fixture([{
        "lines": [(f"Original technical report paragraph {index}: preserve native figures.", 50, 750 - index * 25)
                  for index in range(15)]
    }])))
    figure = PdfReader(io.BytesIO(_build_smask_pdf()))
    writer = PdfWriter()
    writer.add_page(native.pages[0])
    # pypdf 7 refuses to rewrite the contents of a page that no writer owns
    # (`PageObject.replace_contents()` is gone there), so the figure is merged
    # onto the copy the writer holds instead of onto the reader's page.
    writer.pages[0].merge_page(figure.pages[0])
    if include_scan:
        scanned = PdfReader(io.BytesIO(_scanned_pdf(1)))
        writer.add_page(scanned.pages[0])
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class PDFImageSourceTest(unittest.TestCase):
    def read_both(self, content, force_scanned=False):
        files = {"file": ("mixed-figure.pdf", content)}
        data = {"engine_options": json.dumps({"pdf_force_scanned": force_scanned})}
        with patch("app.application.discover", return_value={}), TestClient(create_app(Settings(auth=False))) as client:
            url = "/api/v1/parse/file?"
            unary = client.post(url + "include_images=true", files=files, data=data).json()["data"]
            response = client.post(url + "format=multipart", files=files, data=data)
            header = f"Content-Type: {response.headers['content-type']}\r\n\r\n".encode()
            parts = list(BytesParser(policy=policy.default).parsebytes(header + response.content).iter_parts())
        meta = json.loads(parts[0].get_payload(decode=True))["data"]
        self.assertEqual(unary["markdown"], meta["markdown"])
        self.assertEqual(unary["source_blocks"], meta["source_blocks"])
        self.assertEqual(json.loads(parts[-1].get_payload(decode=True)),
                         {"type": "complete", "success": True, "image_count": len(parts) - 2})
        unary_images = {i["original_ref"]: hashlib.sha256(base64.b64decode(i["data"])).hexdigest()
                        for i in unary["images"]}
        streamed_images = {unquote(i["X-Original-Ref"]): hashlib.sha256(i.get_payload(decode=True)).hexdigest()
                           for i in parts[1:-1]}
        self.assertEqual(unary_images, streamed_images)
        return [(unary["metadata"], unary_images), (meta["metadata"], streamed_images)]

    def test_mixed_pdf_preserves_native_figure_identity(self):
        expected = {
            "images/mixed-figure_p1_img1.jpg": "pdf_text_layer",
            "images/mixed-figure_page_2.jpg": "scanned_pdf",
        }
        for metadata, images in self.read_both(mixed_image_pdf()):
            self.assertEqual(metadata["scanned_page_count"], 1)
            self.assertEqual(metadata["embedded_image_count"], 1)
            self.assertEqual(metadata["image_source_type"], "scanned_pdf")
            self.assertEqual(json.loads(metadata.get("image_source_types", "{}")), expected)
            self.assertEqual(set(images), set(expected))

    def test_native_only_pdf_marks_its_figure_as_native(self):
        for metadata, images in self.read_both(mixed_image_pdf(include_scan=False)):
            self.assertEqual(metadata["scanned_page_count"], 0)
            self.assertEqual(json.loads(metadata.get("image_source_types", "{}")), {
                reference: "pdf_text_layer" for reference in images
            })
            self.assertEqual(len(images), 1)

    def test_forced_scan_keeps_every_page_on_the_scan_path(self):
        for metadata, images in self.read_both(mixed_image_pdf(), force_scanned=True):
            self.assertEqual(metadata["scanned_page_count"], 2)
            source_types = json.loads(metadata.get("image_source_types", "{}"))
            self.assertEqual(len(images), 2)
            self.assertTrue(all(source_types.get(reference, metadata["image_source_type"]) == "scanned_pdf"
                                for reference in images))

    def test_native_vector_clips_receive_native_source_metadata(self):
        image = io.BytesIO()
        Image.new("RGB", (80, 80), "blue").save(image, format="JPEG")
        reference = "images/mixed-figure_p1_vec1.jpg"
        clip = (reference, base64.b64encode(image.getvalue()).decode(), 200, "Figure 1: flow diagram")
        with patch("docreader.parser.pdf_parser._extract_vector_figure_clips", return_value=[clip]):
            results = self.read_both(mixed_image_pdf(include_scan=False))
        for metadata, images in results:
            self.assertEqual(metadata["vector_figure_count"], 1)
            self.assertEqual(len(images), 2)
            self.assertIn(reference, images)
            self.assertEqual(json.loads(metadata.get("image_source_types", "{}")), {
                name: "pdf_text_layer" for name in images
            })


if __name__ == "__main__":
    unittest.main()
