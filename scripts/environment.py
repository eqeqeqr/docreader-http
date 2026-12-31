"""Keep discovery usable before uv sync: standard library only."""

import ctypes.util
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
SCOOP = Path(os.environ.get("SCOOP", Path.home() / "scoop")) / "apps"
TOOLS = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "DocReader" / "tools"


def prepend(directory):
    path = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join([str(directory), *(p for p in path if p != str(directory))])


def select_java():
    """Select a working runtime for this process only, including stale Scoop shells."""
    exe = "java.exe" if WINDOWS else "java"
    candidates = []
    if os.getenv("JAVA_HOME"):
        candidates.append(Path(os.environ["JAVA_HOME"]) / "bin" / exe)
    if found := shutil.which(exe):
        candidates.append(Path(found))
    if WINDOWS:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                home = winreg.QueryValueEx(key, "JAVA_HOME")[0]
                candidates.append(Path(os.path.expandvars(home)) / "bin" / exe)
        except OSError:
            pass
        candidates.extend(SCOOP.glob("*/current/bin/java.exe"))
        for vendor in ("Eclipse Adoptium", "Java", "Microsoft"):
            candidates.extend((Path(os.environ["ProgramFiles"]) / vendor).glob("*/bin/java.exe"))
    else:
        candidates.extend(Path("/usr/lib/jvm").glob("*/bin/java"))
    for java in dict.fromkeys(candidates):
        if not java.is_file():
            continue
        try:
            p = subprocess.run([java, "-version"], capture_output=True, timeout=6)
        except (OSError, subprocess.TimeoutExpired):
            continue
        match = re.search(rb'version "(?:1\.)?(\d+)', p.stderr + p.stdout)
        if not p.returncode and match and int(match[1]) >= 11:
            real = java.resolve()
            prepend(real.parent)
            if real.parent.name == "bin":
                os.environ["JAVA_HOME"] = str(real.parents[1])
            return int(match[1])
    return None


def discover():
    """Return unavailable components and actionable remedies."""
    issues = {}
    if not select_java():
        issues["java"] = "OpenDataLoader 需要 Java 11+，请安装 OpenJDK 17 或设置 JAVA_HOME"
    if WINDOWS:
        programs = Path(os.environ["ProgramFiles"])
        paths = [
            SCOOP / "libreoffice/current/LibreOffice/SourceDir/program",
            programs / "LibreOffice/program",
            SCOOP / "imagemagick/current",
            *programs.glob("ImageMagick-*"),
            programs / "Antiword",
            TOOLS / "libreoffice/program",
            TOOLS / "imagemagick",
            TOOLS / "antiword/ucrt64/bin",
            TOOLS / "rsvg",
        ]
        for path in paths:
            if path.is_dir():
                prepend(path)
    if not shutil.which("soffice"):
        issues["office"] = "旧版 Office 转换需要 LibreOffice (soffice)"
    antiword = shutil.which("antiword")
    if not antiword or (WINDOWS and zipfile.is_zipfile(antiword)):
        issues["antiword"] = "DOC 备用提取需要原生 Antiword，请运行安装脚本（PyPI 同名包是 LibreOffice 包装器）"
    if not shutil.which("magick" if WINDOWS else "convert"):
        issues["wmf"] = "PPT 的 WMF 图形需要支持 WMF 的 ImageMagick"
    elif sys.platform == "linux":
        try:
            formats = subprocess.run(["convert", "-list", "format"], capture_output=True, timeout=5)
            if not re.search(rb"^\s*WMF\*?\s+\S+\s+r", formats.stdout, re.M):
                issues["wmf"] = "ImageMagick 缺少 WMF 解码器，请安装匹配的 libmagickcore extra 包"
        except (OSError, subprocess.TimeoutExpired):
            issues["wmf"] = "无法检查 ImageMagick 的 WMF 解码器"
    if not shutil.which("rsvg-convert"):
        issues["svg"] = "PPT 的 SVG 图形需要 librsvg (rsvg-convert)"
    if sys.platform == "linux" and not ctypes.util.find_library("seccomp"):
        issues["sandbox"] = "原生转换需要 libseccomp2"
    if WINDOWS:
        for key, exe in (("office", "soffice"), ("wmf", "magick")):
            path = shutil.which(exe)
            if path and Path(path).is_relative_to(SCOOP):
                issues[key] = f"{exe} 需要可供 AppContainer 读取的副本，请运行安装脚本"
        if path := shutil.which("soffice"):
            if not all((Path(path).parent / name).is_file() for name in ("python.exe", "mergedlo.dll", "pyuno.pyd")):
                issues["office"] = "请安装带 Python、UNO 和 LibreOfficeKit 的完整版 LibreOffice"
        try:
            from docreader.parser.windows_office import check_sandbox

            check_sandbox()
        except Exception as exc:
            issues["sandbox"] = f"原生转换隔离失败，请检查 Windows 10+ AppContainer、icacls 权限：{exc}"
    elif sys.platform not in ("linux", "darwin"):
        issues["sandbox"] = "该平台不支持原生转换隔离"
    try:
        from markitdown import MarkItDown
    except (ImportError, OSError):
        issues["markitdown"] = "MarkItDown 无法加载，PPT 和 CSV 不可用：uv sync --locked"
    if not importlib.util.find_spec("pypdfium2"):
        issues["pdfium"] = "内置 PDF 和扫描页渲染需要 PDFium：uv sync --locked"
    if not importlib.util.find_spec("opendataloader_pdf"):
        issues["opendataloader"] = "缺少 OpenDataLoader：uv sync --locked"
    if any(not importlib.util.find_spec(name) for name in ("rapidocr", "cv2", "onnxruntime")):
        issues["preprocess"] = "图片预处理依赖缺失：uv sync --locked"
    else:
        models = Path(importlib.util.find_spec("rapidocr").origin).parent / "models"
        if not all((models / name).is_file() for name in (
            "PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx", "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
        )):
            issues["preprocess"] = "RapidOCR 模型缺失：uv sync --locked --reinstall-package rapidocr"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as browser:
            executable = Path(browser.webkit.executable_path)
            ready = executable.is_file()
        if ready and sys.platform == "linux":
            # WebKit headless loads WPE; installed browser files alone do not
            # imply the distribution supplies all its shared libraries.
            bundle = executable.parent / "minibrowser-wpe"
            if (bundle / "bin/MiniBrowser").is_file() and shutil.which("ldd"):
                env = os.environ.copy()
                env["LD_LIBRARY_PATH"] = os.pathsep.join([str(bundle / "lib"), str(bundle / "sys/lib")])
                deps = subprocess.run(["ldd", bundle / "bin/MiniBrowser"], env=dict(env, LC_ALL="C"),
                                      timeout=5, capture_output=True)
                # Playwright also checks these dlopen dependencies, invisible to ldd.
                if (deps.returncode or b"not found" in deps.stdout
                        or not all(ctypes.util.find_library(lib) for lib in ("GLESv2", "x264"))):
                    issues["webkit"] = "WebKit 缺少运行库：uv run playwright install-deps webkit"
    except Exception:
        ready = False
    if not ready:
        issues["webkit"] = "URL 解析需要 WebKit：uv run playwright install webkit"
    return issues
