"""Read-only checks. Strict probes use disposable, locally generated documents."""

import argparse
import io
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.environment import ROOT, discover

RECHECK = "uv run --no-sync python scripts/check_dependencies.py --strict"
INSTALL = "uv run --no-project python scripts/install_dependencies.py"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def pdf(engine):
    from docreader.parser import Parser
    from docreader.tests.test_source_locator_pdf import pdf_fixture

    content = pdf_fixture([{"lines": [
        (f"DocReader test paragraph {i} with amount 12345.", 40, 720 - 45 * i)
        for i in range(8)
    ]}])
    doc = Parser().parse_file("check.pdf", "pdf", content, engine, {"odl_hybrid": "off"})
    require("12345" in doc.content, f"{engine} PDF 正文提取失败")


def webkit():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.webkit.launch(timeout=15000)
        page = browser.new_page()
        page.set_content("<article>DocReader WebKit</article>")
        require(page.inner_text("article") == "DocReader WebKit", "WebKit 未能渲染测试页")
        browser.close()


def preprocess():
    from PIL import Image, ImageDraw, ImageFont
    from docreader.config import CONFIG
    from docreader.preprocess import PreprocessLimits, PreprocessRunner

    image = Image.new("RGB", (940, 640), "white")
    draw = ImageDraw.Draw(image)
    for i in range(10):
        draw.text((65, 55 + 49 * i), f"DocReader paragraph {i}: sample text for page alignment.",
                  font=ImageFont.load_default(size=28), fill="black")
    sample = io.BytesIO()
    image.rotate(5, fillcolor="white").save(sample, format="JPEG")
    runner = PreprocessRunner(PreprocessLimits.from_config(CONFIG))
    try:
        response = runner.run(sample.getvalue(), None)
        require(response.status in {"ok", "low_quality"} and response.n_boxes > 0,
                f"RapidOCR 未检测到文字：{response.status}")
    finally:
        runner.close()


def vector(suffix):
    from docreader.parser.pptx_media import rasterize_media_bytes
    from PIL import Image

    # Placeable WMF containing a rectangle; never pass user files to these probes.
    sample = bytes.fromhex(
        "d7cdc69a000000000000e803e803e80300000000f954010009000003180000000100070000000000"
        "050000000c02e803e803070000001b048403840364006400030000000000"
    ) if suffix == "wmf" else (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">'
        b'<rect width="32" height="32" fill="red"/></svg>'
    )
    output = rasterize_media_bytes("probe." + suffix, sample)
    require(output, f"PPT {suffix} 转 PNG 失败，请检查解码器和隔离权限")
    with Image.open(io.BytesIO(output), formats=("PNG",)) as img:
        img.verify()


def office(folder):
    from docx import Document
    from docreader.parser.office_process import SandboxExecutor
    from openpyxl import Workbook, load_workbook
    from pptx import Presentation

    doc = Document()
    doc.add_paragraph("DocReader sample 12345")
    doc.save(folder / "probe.docx")
    book = Workbook()
    book.active["A1"] = "DocReader 42"
    book.save(folder / "sheet.et")
    shutil.copyfile(ROOT / "docreader/tests/fixtures/pres.ppt", folder / "slides.ppt")
    for source, ext in (("probe.docx", "doc"), ("probe.doc", "docx"),
                        ("sheet.et", "xlsx"), ("slides.ppt", "pptx")):
        target = (folder / source).with_suffix("." + ext)
        target.unlink(missing_ok=True)
        try:
            _, stderr, code = SandboxExecutor().execute_in_sandbox([
                shutil.which("soffice"), "--headless", "-env:UserInstallation=" + (folder / "profile").as_uri(),
                "--convert-to", ext, "--outdir", str(folder), str(folder / source),
            ])
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(f"LibreOffice {source} 转 {ext} 失败：{exc}") from exc
        require(not code and target.is_file(), f"LibreOffice 转 {ext} 失败：{stderr[:200]!r}")
    require("12345" in Document(folder / "probe.docx").paragraphs[0].text, "Office 转换丢失正文")
    require(load_workbook(folder / "sheet.xlsx").active["A1"].value == "DocReader 42", "Excel 转换丢失单元格")
    require(len(Presentation(folder / "slides.pptx").slides) > 1, "PPT 转换丢失页面")


def antiword():
    from docreader.parser.doc_parser import DocParser

    sample = ROOT / "docreader/tests/fixtures/text.doc"
    doc = DocParser()._parse_with_antiword(str(sample))
    require("Fixture Document" in doc.content, "Antiword 未能读取 DOC 正文")


def check(strict=False):
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        import uvicorn
        from app.application import create_app
        from app.config import Settings

        create_app(Settings(auth=False)).openapi()
        issues = discover()
    except Exception as exc:
        print(f"[核心环境失败] {exc}\n修复：{INSTALL}")
        return 1
    print(f"[可用] Python {sys.version.split()[0]} / Uvicorn {uvicorn.__version__} / FastAPI / Parser")
    if strict:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            tests = {
                "builtin": lambda: pdf("builtin"), "markitdown": lambda: pdf("markitdown"),
                "opendataloader": lambda: pdf("opendataloader"), "webkit": webkit,
                "office": lambda: office(folder), "antiword": antiword,
                "wmf": lambda: vector("wmf"), "svg": lambda: vector("svg"), "preprocess": preprocess,
            }
            for key, test in tests.items():
                if key in issues or (key == "opendataloader" and "java" in issues):
                    continue
                if key in {"office", "antiword", "wmf", "svg"} and "sandbox" in issues:
                    continue
                try:
                    test()
                    print(f"[通过] {key}", flush=True)
                except Exception as exc:
                    issues[key] = f"功能自检失败：{str(exc)[:400] or type(exc).__name__}"
    for key, explanation in issues.items():
        print(f"[受限] {key}：{explanation}")
    if issues:
        print(f"修复：{INSTALL}\n复检：{RECHECK}")
    print("服务状态：", "degraded" if issues else "ok")
    return int(strict and bool(issues))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--strict", action="store_true", help="用真实样本验收本地能力")
    sys.exit(check(cli.parse_args().strict))
