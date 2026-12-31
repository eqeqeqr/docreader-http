import ipaddress
import os
import secrets
import subprocess
from pathlib import Path

from dotenv import dotenv_values, load_dotenv, set_key
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from scripts.environment import ROOT


def _private_config(path: Path):
    path.touch(mode=0o600, exist_ok=True)
    if os.name == "nt":
        # A fresh file inherits permissions from its directory on Windows.
        import getpass

        subprocess.run(
            ["icacls", path, "/inheritance:r", "/grant:r", f"{getpass.getuser()}:F"],
            check=True, stdout=subprocess.DEVNULL,
        )
    else:
        path.chmod(0o600)


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    auth: bool = True
    api_key: SecretStr = SecretStr("")
    docs: bool = True
    file_mb: int = Field(default=50, gt=0)
    image_mb: int = Field(default=20, gt=0)
    workers: int = Field(default=4, gt=0)
    timeout: float = Field(default=300, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_auth(self):
        if not self.auth and self.host != "localhost" and not ipaddress.ip_address(self.host).is_loopback:
            raise ValueError("仅允许在回环地址关闭认证")
        if self.auth and not self.api_key.get_secret_value().strip():
            raise ValueError("未配置 DOCREADER_API_KEY")
        return self

    @classmethod
    def load(cls):
        path = ROOT / ".env"
        load_dotenv(path, override=False)
        value = os.getenv("DOCREADER_AUTH_ENABLED", "true")
        if value.lower() not in ("false", "off", "no", "0") and not os.getenv("DOCREADER_API_KEY"):
            key = secrets.token_urlsafe(32)
            _private_config(path)
            if "DOCREADER_API_KEY" in dotenv_values(path):
                # Docker --env-file treats the quotes as part of the token.
                set_key(path, "DOCREADER_API_KEY", key, quote_mode="never")
                _private_config(path)
            else:
                with path.open("a", encoding="utf-8") as f:
                    f.write(f"\nDOCREADER_API_KEY={key}\n")
            os.environ["DOCREADER_API_KEY"] = key
            print(f"已生成访问密钥，请从 {path} 读取 DOCREADER_API_KEY。")
        return cls(
            host=os.getenv("DOCREADER_HOST", "127.0.0.1"),
            port=os.getenv("DOCREADER_PORT", "8000"),
            auth=value,
            api_key=os.getenv("DOCREADER_API_KEY", ""),
            docs=os.getenv("DOCREADER_DOCS_ENABLED", "true"),
            file_mb=os.getenv("MAX_FILE_SIZE_MB", "50"),
            image_mb=os.getenv("DOCREADER_JSON_IMAGE_MB", "20"),
            workers=os.getenv("MAX_CONCURRENT_PARSES", "4"),
            timeout=os.getenv("PARSE_TIMEOUT_SECONDS", "300"),
        )
