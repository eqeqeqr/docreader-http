"""Parser lifetime and laziness behind HTTP streaming."""
import io
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import pytest

from docreader.parser import Parser, pdf_parser, opendataloader_parser as odl


def _scanned_pdf(page_count=2):
    buffer = io.BytesIO()
    pages = [Image.new("RGB", (64, 64), color) for color in ("white", "black")]
    sequence = (pages * ((page_count // len(pages)) + 1))[:page_count]
    sequence[0].save(buffer, format="PDF", save_all=True, append_images=sequence[1:])
    return buffer.getvalue()


def test_metadata_precedes_lazy_scanned_page_rendering():
    with patch.object(pdf_parser, "CONFIG", replace(pdf_parser.CONFIG, pdf_render_parallelism=1)), \
            patch.object(pdf_parser, "_render_page_to_jpeg", wraps=pdf_parser._render_page_to_jpeg) as render, \
            Parser().parse_file_stream("scan.pdf", "pdf", _scanned_pdf(), "builtin", {"pdf_force_scanned": True}) as stream:
        assert stream.image_count == 2
        assert render.call_count == 0
        for i in (1, 2):
            image = next(stream.images)
            assert image.ref_path == f"images/scan_page_{i}.jpg"
            assert image.image_data.startswith(b"\xff\xd8")
            assert render.call_count == i
        assert not list(stream.images)


def test_cancelling_after_metadata_removes_temporary_pdf(monkeypatch):
    write = pdf_parser._write_pdf_temp_file
    paths = []

    def record(content):
        path = write(content)
        paths.append(Path(path))
        return path

    monkeypatch.setattr(pdf_parser, "_write_pdf_temp_file", record)
    with Parser().parse_file_stream("scan.pdf", "pdf", _scanned_pdf(), "builtin", {"pdf_force_scanned": True}) as stream:
        assert stream.image_count == 2
        assert len(paths) == 1 and paths[0].exists()
    assert not paths[0].exists()


@pytest.mark.parametrize("case", ["normal", "error", "low_text"])
def test_opendataloader_filters_images_and_cleans_up(monkeypatch, case):
    dirs = []
    buf = io.BytesIO()
    Image.new("RGB", (180, 120), "blue").save(buf, format="PNG")

    def convert(pdf_path, output_dir, image_dir, overrides=None):
        dirs.append(Path(output_dir))
        if case == "error":
            raise RuntimeError("odl jvm boom")
        Image.new("RGB", (16, 16), "red").save(Path(image_dir) / "tiny.png")
        text = "![tiny](<images/tiny.png>)\n"
        if case == "normal":
            (Path(image_dir) / "fig.png").write_bytes(buf.getvalue())
            text += "\n正文内容足够长以通过最小文本阈值。\n\n![fig](<images/fig.png>)\n"
        (Path(output_dir) / Path(pdf_path).with_suffix(".md").name).write_text(text, encoding="utf-8")

    monkeypatch.setattr(odl, "_run_convert", convert)
    monkeypatch.setattr(odl, "opendataloader_available", lambda *_: (True, ""))
    monkeypatch.setattr(odl, "CONFIG", replace(odl.CONFIG, odl_max_images=2))
    args = ("内部.pdf", "pdf", _scanned_pdf(4), "opendataloader")
    if case == "error":
        with pytest.raises(RuntimeError, match="odl jvm boom"):
            Parser().parse_file_stream(*args)
    else:
        with Parser().parse_file_stream(*args) as stream:
            assert not dirs[0].exists()
            images = list(stream.images)
            assert stream.image_count == len(images)
            if case == "normal":
                assert "images/tiny.png" not in stream.document.content
                assert "images/fig.png" in stream.document.content
                assert len(images) == 1 and images[0].ref_path == "images/fig.png"
                assert images[0].image_data == buf.getvalue()
            else:
                assert len(images) == 2
                unary = Parser().parse_file(*args)
                assert len(unary.images) == 2
                for doc in (unary, stream.document):
                    assert doc.metadata["image_source_type"] == "scanned_pdf"
                    assert len(doc.source_blocks) == doc.content.count("![") == 2
    assert dirs and not any(d.exists() for d in dirs)
