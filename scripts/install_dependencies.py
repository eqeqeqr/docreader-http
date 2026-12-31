"""Cross-platform bootstrap. Run with uv run --no-project python scripts/install_dependencies.py."""

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def windows_tools(issues):
    import requests
    from scripts.environment import SCOOP, TOOLS

    # AppContainer cannot load DLLs from user-private Scoop installs. Grant
    # read/execute on a separate tool copy, never on the user's application tree.
    sources = {
        "office": ("libreoffice", SCOOP / "libreoffice/current/LibreOffice/SourceDir"),
        "wmf": ("imagemagick", SCOOP / "imagemagick/current"),
    }
    downloads = {
        "antiword": (
            "https://repo.msys2.org/mingw/ucrt64/mingw-w64-ucrt-x86_64-antiword-0.37-3-any.pkg.tar.zst",
            "e5faf4c82a57ff1861d75c10fe3f51fb10c2dcb5d1a5d9fc7006701e3e23b8fb",
        ),
        "svg": (
            "https://github.com/miyako/console-rsvg-convert/releases/download/2.2.1/rsvg-convert-windows-x64.exe",
            "9e3b7fc53e87c1d001fa4fa7f16f195bb8f896a2d932301c1f5913e2c4f49b96",
        ),
    }
    if not (issues.keys() & (sources.keys() | downloads.keys())):
        return
    try:
        TOOLS.mkdir(parents=True, exist_ok=True)
        # LibreOffice probes its installation via FindFirstFile on the parent.
        subprocess.run(["icacls", TOOLS, "/grant:r", "*S-1-15-2-1:RX"],
                       check=True, stdout=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"无法准备隔离工具目录 {TOOLS}：{exc}")
        return
    for feature in issues:
        if feature in sources:
            name, source = sources[feature]
            if not source.is_dir():
                continue
        elif feature in downloads and platform.machine().lower() in ("amd64", "x86_64"):
            name = "rsvg" if feature == "svg" else "antiword"
        else:
            continue
        try:
            print("准备 Windows 隔离工具：", name, flush=True)
            with tempfile.TemporaryDirectory(dir=TOOLS) as tmp:
                dest = Path(tmp) / name
                dest.mkdir()
                subprocess.run(["icacls", dest, "/grant", "*S-1-15-2-1:(OI)(CI)RX"],
                               check=True, stdout=subprocess.DEVNULL)
                if feature in sources:
                    shutil.copytree(source, dest, dirs_exist_ok=True, copy_function=shutil.copyfile)
                else:
                    url, digest = downloads[feature]
                    r = requests.get(url, timeout=60)
                    r.raise_for_status()
                    if hashlib.sha256(r.content).hexdigest() != digest:
                        raise ValueError("下载文件 SHA-256 校验失败")
                    if feature == "svg":
                        (dest / "rsvg-convert.exe").write_bytes(r.content)
                    else:
                        archive = Path(tmp) / "antiword.tar.zst"
                        archive.write_bytes(r.content)
                        subprocess.run(["tar.exe", "-xf", archive, "-C", dest, "ucrt64"], check=True)
                dest.rename(TOOLS / name)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"{name} 安装失败：{exc}。检查 {TOOLS / name} 和网络后重新安装。")


def install_tools():
    from scripts.environment import WINDOWS, discover
    from app.config import Settings

    Settings.load()

    issues = discover()
    if WINDOWS:
        for feature, package in {
            "java": "EclipseAdoptium.Temurin.17.JRE",
            "office": "TheDocumentFoundation.LibreOffice",
            "wmf": "ImageMagick.ImageMagick",
        }.items():
            if feature in issues and shutil.which("winget") and not (
                (feature == "office" and shutil.which("soffice"))
                or (feature == "wmf" and shutil.which("magick"))
            ):
                subprocess.run(["winget", "install", "--exact", "--id", package, "--source", "winget"])
        windows_tools(issues)
    elif sys.platform == "linux" and shutil.which("apt-get"):
        packages = {
            "java": "default-jre-headless", "office": "libreoffice",
            "antiword": "antiword", "svg": "librsvg2-bin", "wmf": "imagemagick",
            "sandbox": "libseccomp2",
        }
        missing = [pkg for key, pkg in packages.items() if key in issues]
        sudo = [] if os.geteuid() == 0 else ["sudo"]
        can_install = not sudo or (sys.stdin.isatty() and shutil.which("sudo"))
        if missing and can_install:
            # Minimal Debian/Ubuntu installs can start with an empty apt cache.
            subprocess.run([*sudo, "apt-get", "update"])
        if "wmf" in issues and shutil.which("apt-cache"):
            codecs = subprocess.run(["apt-cache", "search", r"^libmagickcore-[67]\.q16-[0-9]+-extra$"],
                                    capture_output=True, text=True).stdout.splitlines()
            if codecs:
                missing.append(codecs[-1].split()[0])
        if not can_install:
            if missing:
                print("需要管理员权限：sudo apt-get update 后执行 sudo apt-get install", *missing)
            if "webkit" in issues:
                print("安装浏览器运行库：uv run playwright install-deps webkit")
        else:
            if missing:
                subprocess.run([*sudo, "apt-get", "install", "-y", "--no-install-recommends",
                                *missing, "fonts-liberation", "fonts-wqy-zenhei"])
            if "webkit" in issues:
                subprocess.run([sys.executable, "-m", "playwright", "install-deps", "webkit"])
    if "webkit" in issues:
        os.environ.setdefault("PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT", "180000")
        subprocess.run([sys.executable, "-m", "playwright", "install", "webkit"])

    from scripts.check_dependencies import check

    return check(strict=True)


def main():
    os.chdir(ROOT)
    uv = shutil.which("uv")
    if not uv:
        if subprocess.call([sys.executable, "-m", "pip", "install", "--user", "uv"]):
            print("请先安装 uv：https://docs.astral.sh/uv/getting-started/installation/")
            return 1
    command = [uv] if uv else [sys.executable, "-m", "uv"]
    os.environ.setdefault("UV_HTTP_TIMEOUT", "180")
    if subprocess.call([*command, "sync", "--locked", "--native-tls"]):
        print("Python 依赖同步失败，请检查网络和 uv 版本，修复后重新运行安装脚本。")
        return 1
    # Run the second phase in the project interpreter, even with a system Python bootstrap.
    return subprocess.call([*command, "run", "--no-sync", "python", __file__, "--tools"])


if __name__ == "__main__":
    sys.exit(install_tools() if sys.argv[1:] == ["--tools"] else main())
