# DocReader HTTP

上传文件或提交网页地址，获取 Markdown、图片、元数据和可用的原文位置。基于腾讯 [WeKnora DocReader](https://github.com/Tencent/WeKnora/tree/main/docreader) 的 Python 解析器，使用 FastAPI 直接提供 HTTP 服务。单机 CPU 即可运行，不需要 WeKnora 后端、数据库、对象存储或模型服务。

解析时可能使用临时文件。请求结束后不保存业务数据；原文件、解析结果、图片保存与链接替换由调用方负责。图片预处理用于纠偏、裁剪和方向判断，扫描页的最终 OCR 由调用方完成。

## 先跑起来

Windows 和 Linux 在项目根目录使用相同命令：

```shell
uv run --no-project python scripts/install_dependencies.py
uv run python main.py
```

- 已有 Python 但缺少 uv：执行 `python scripts/install_dependencies.py`（Linux 可用 `python3`）。若系统禁止用户级 pip 安装，请先[安装 uv](https://docs.astral.sh/uv/getting-started/installation/)。
- 安装器通过 `uv sync --locked` 准备 Python 3.11 环境，发现或安装本地工具及 WebKit，然后跑真实样本。可以重复执行。安装完成后，日常启动只需第二条命令。离线可用 `uv run --no-sync python main.py`。
- 默认地址 `http://127.0.0.1:8000`，以启动日志或 `.env` 里的 `DOCREADER_PORT` 为准。浏览器访问 `/health`、`/docs`；OpenAPI 为 `/openapi.json`。
- 首次安装或启动会在项目根目录 `.env` 生成 `DOCREADER_API_KEY`。在 Swagger 的 **Authorize** 中只粘贴密钥值；代码请求使用 `Authorization: Bearer <密钥>`。系统环境变量优先于 `.env`。

### 自检

```shell
uv run --no-sync python scripts/check_dependencies.py
uv run --no-sync python scripts/check_dependencies.py --strict
```

第一条检查本机环境，不安装软件。第二条用本地样本验证三种 PDF 引擎、WebKit 渲染、Office 转换、Antiword、WMF、SVG 和图片预处理。安装器与严格检查任一必需项失败均返回非零退出码。

启动时只做轻量检查。`GET /health` 返回 `{"status":"ok"}` 或 `{"status":"degraded"}`。`degraded` 表示发现局部依赖缺失，可用 `GET /api/v1/engines` 查看 `limitations`。轻量检查不能代替严格验收；核心环境无法初始化时服务停止启动。

## 调用示例

以下 Python 示例可在项目根目录用 `uv run python` 执行。先启动服务，然后用另一个终端运行：

```python
import os
from pathlib import Path
import requests
from dotenv import load_dotenv

load_dotenv(".env")
base = "http://127.0.0.1:" + os.getenv("DOCREADER_PORT", "8000")
client = requests.Session()
client.headers["Authorization"] = "Bearer " + os.environ["DOCREADER_API_KEY"]

def parse(path, **query):
    with Path(path).open("rb") as file:
        response = client.post(base + "/api/v1/parse/file", params=query,
                               files={"file": file}, timeout=320)
    response.raise_for_status()
    return response

sample = "docreader/tests/fixtures/text.doc"  # 也可换成自己的 PDF 等文件
data = parse(sample, include_images=True).json()["data"]
print(data["markdown"][:300], data["warnings"])
for block in data["source_blocks"]:
    print(data["markdown"][block["start"]:block["end"]], block["locator"])

Path("result.zip").write_bytes(parse(sample, format="zip").content)

page = client.post(base + "/api/v1/parse/url",
                   json={"url": "https://example.com/"}, timeout=90)
page.raise_for_status()
print(page.json()["data"]["markdown"][:200])
```

小文件可用标准库检查 Multipart 各段。下面的示例沿用上面的 `parse` 和 `sample`，会将整个响应读入内存；大文件请使用支持 `multipart/mixed` 的增量解析器，逐张消费图片。

```python
import json
from email import policy
from email.parser import BytesParser
from urllib.parse import unquote

response = parse(sample, format="multipart")
header = f"Content-Type: {response.headers['Content-Type']}\r\n\r\n".encode()
message = BytesParser(policy=policy.default).parsebytes(header + response.content)
first, *images, last = message.iter_parts()
meta = json.loads(first.get_payload(decode=True))
end = json.loads(last.get_payload(decode=True))
if (message.defects or end.get("type") != "complete" or not end.get("success")
        or end["image_count"] != len(images)):
    raise ValueError("图片流不完整")
for image in images:
    print(unquote(image["X-Original-Ref"]), len(image.get_payload(decode=True)))
```

## 接口

`/api/v1/*` 默认需要 Bearer 认证。`X-Request-ID` 可选，响应头回传；未传或格式无效时自动生成。普通 JSON 成功体为 `{"code":0,"message":"success","request_id":"...","data":{...}}`。失败时 `code` 为 HTTP 状态码，`data` 为 `null`。

| 方法与路径 | 输入 / 结果 |
|---|---|
| `POST /api/v1/parse/file` | 表单 `file`，可选 `file_type`、`engine`、`engine_options`（JSON 字符串） |
| `POST /api/v1/parse/url` | JSON `{"url":"https://example.com/","title":"可选标题"}`，仅允许通过网络访问检查的 HTTP(S) 地址 |
| `POST /api/v1/image/preprocess` | 表单 `file`，最大 20 MiB；返回 `image`（JPEG Base64 或 null）、`status`、`fallback_needed`、`theta`、`residual`、`flip`、`n_boxes`、`n_kept`；需要回退时使用原图 |
| `GET /api/v1/engines` | 引擎、支持的扩展名、可用状态及限制 |
| `POST /api/v1/engines/check` | 如 `{"config_overrides":{"odl_hybrid":"off"}}`，使用覆盖配置检查引擎 |
| `GET /api/v1/info` | 版本、构建、能力和限制 |

两种解析接口共用查询参数：

| `format` | `include_images` 默认值 | 返回 |
|---|---|---|
| `json`（默认） | false | `data.markdown`、`images`、`image_count`、`metadata`、`source_blocks`、`warnings` 及输入信息。开启图片后，`images[].data` 是 Base64。 |
| `zip` | true | `document.md`、`manifest.json`、可选 `metadata.json`、`source_blocks.json` 与图片。清单 `data.images[].path` 是归档实际路径，重名会加序号。 |
| `multipart` | true | `multipart/mixed` 首段 JSON `type=meta`，随后为二进制图片，末段 JSON `type=complete`。须验证 `success` 和实发数量，缺少结束段视为失败。 |

`include_metadata`、`include_source_blocks` 默认 true。图片以 `original_ref` 关联 Markdown；Multipart 通过 `Content-ID` 编号，`X-Original-Ref` 和 `X-Source-Type` 使用 URL 百分号编码。`include_images=false` 只返回引用，不渲染可延迟的扫描页。网页中的远程图片可能仅保留 URL。

`source_blocks` 使用最终 Markdown 的 Unicode 码点区间 `[start,end)`，页码从 1 开始。`locator.bbox` 为页面左上角原点的归一化 `[左,上,右,下]`。某些格式只有页码或没有位置；需要 PDF 区域定位时优先使用 `builtin`。替换 Markdown 图片链接会改变偏移，请保留原文和引用映射。

### 选引擎

- `auto`（默认）沿用注册规则。`builtin` 包括 PDF、DOC/DOCX/WPS、XLS/XLSX/ET、Markdown、HTML/MHTML、EPUB、XMind、常见图片等。PPT/PPTX/DPS、CSV 使用 MarkItDown。
- `builtin` PDF 保留逐页混合识别、阅读顺序、数字表格保护、图表裁剪、延迟渲染与定位。强制输出扫描页时传表单 `engine_options='{"pdf_force_scanned":true}'`。
- `builtin` 表格可传 `engine_options='{"xlsx_first_row_as_header":true,"xlsx_percent_as_text":true}'`，将首行作为列名，并按 XLSX 单元格格式显示百分比。`source_blocks` 中的 `sheet`、`row_start`、`row_end` 对应原工作表和原始行号。
- `builtin` EPUB、MHTML 支持 `engine_options='{"extract_images":false}'`，在解析时跳过内嵌图片提取。若只想省略图片字节并保留引用，请改用查询参数 `include_images=false`。
- `markitdown` 可显式处理 PDF、Office、CSV、Markdown 等，以 `/api/v1/engines` 为准。`opendataloader` 仅支持 PDF，需要 Java 11+；本地模式不依赖 Hybrid。可传 `odl_markdown_with_html`、`odl_hybrid`、`odl_hybrid_url`、`odl_hybrid_mode`、`odl_hybrid_fallback`。启用 Hybrid 前需另行配置可访问的后端。
- `400` 参数错误，`401` 密钥错误，`403` URL 被拒绝，`413` 上传或 JSON 图片超限，`415` 格式不支持，`422` 请求校验或解析失败，`429` 并发已满，`502` 网页获取失败，`503` 依赖不可用，`504` 超时。响应开始后无法改状态码，请验证 ZIP 完整性或 Multipart 完成段。

## 配置与排障

在已生成的 `.env` 中按需添加 [配置项](.env.example)，修改后重启。默认单个 Uvicorn 进程、4 个解析槽位、单文件 50 MiB、超时 300 秒、JSON 图片原始字节合计 20 MiB。同步解析超时后，槽位在工作线程实际结束时释放。更多 PDF、预处理及引擎参数见 [docreader/config.py](docreader/config.py)。

- **端口占用**：在 `.env` 设置 `DOCREADER_PORT=8001`。`DOCREADER_AUTH_ENABLED=false` 仅允许绑定回环地址。跨主机访问应由 HTTPS 反向代理提供传输保护，可用 `DOCREADER_DOCS_ENABLED=false` 关闭文档。
- **Windows 10/11 x64**：优先复用已有 Java、LibreOffice、ImageMagick，缺失时尝试 winget。支持 Scoop 的 JDK 8 和 21 并存，运行时选择符合版本的 Java，只调整本进程环境。旧版 Office 需带 Python、UNO 和 LibreOfficeKit 的完整版 LibreOffice。Scoop 工具在需要时复制到 `%LOCALAPPDATA%\DocReader\tools`，请预留约 2 GB。若升级后需重建副本，停止服务、移走对应副本后重跑安装器。
- **Debian / Ubuntu**：安装器使用 apt，交互终端可能要求 sudo。无权限时按提示补装系统软件和 `uv run playwright install-deps webkit`，再以服务运行用户执行安装器。其他 Linux 发行版需按检查提示安装等价软件包。
- **网页不可用**：执行 `uv run playwright install webkit`。默认拦截直接 IP、内网、受限域名和端口，浏览器重定向及子资源也经过检查。明确需要访问指定内部站点时再配置 `SSRF_WHITELIST` 或 `SSRF_WHITELIST_EXTRA`。
- **旧版 Office 或 PPT 图片缺失**：检查 LibreOffice、原生 Antiword、ImageMagick 的 WMF 解码器、`rsvg-convert`。Windows 使用 AppContainer + Job Object，Linux 使用 libseccomp + 进程组；隔离失败不会转为无保护执行。DOC 回退 Antiword 时只保留纯文本，并返回提示。
- **预处理模型损坏**：执行 `uv sync --locked --reinstall-package rapidocr`。RapidOCR 3.10.0 的三个 ONNX 模型随 wheel 安装，不需要 GPU。

## 可选 Docker

先准备带 `DOCREADER_API_KEY` 的 `.env`。镜像不包含本地 `.env`，启动时传入；示例只对宿主机回环地址发布端口。

```shell
docker build -t docreader-http:local .
docker run --rm --network none docreader-http:local python scripts/check_dependencies.py --strict
docker run --rm --env-file .env -e DOCREADER_HOST=0.0.0.0 -e DOCREADER_PORT=8000 -e DOCREADER_AUTH_ENABLED=true -p 127.0.0.1:8000:8000 docreader-http:local
```

## 测试与来源

`uv run --locked --group test python -m pytest -q`。平台限定用例和缺少上游大型 `testdata/rag_test` 数据的用例会跳过。Windows x64 和 Ubuntu 24.04 x64（WSL 隔离环境）已分别通过 9 项严格检查。部署到新机器时，请按[自检](#自检)说明重新运行严格检查。

解析器及 [测试样本](https://github.com/Tencent/WeKnora/tree/main/docreader/tests/fixtures) 来自腾讯 WeKnora，许可见 [LICENSE](LICENSE)。[ImageMagick 策略](docreader/parser/magick/policy.xml) 基于腾讯的 [DocReader 策略](https://github.com/Tencent/WeKnora/blob/main/docker/docreader-imagemagick-policy.xml)。Windows x64 缺少相应工具时，安装器从 [MSYS2](https://repo.msys2.org/mingw/ucrt64/) 获取 Antiword，从 [console-rsvg-convert](https://github.com/miyako/console-rsvg-convert/releases/tag/2.2.1) 获取转换器，按 [安装脚本](scripts/install_dependencies.py) 中固定的 SHA-256 验证。第三方软件各自适用其原有许可。
