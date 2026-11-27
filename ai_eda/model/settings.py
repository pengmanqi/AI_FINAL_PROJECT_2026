"""Local model name and endpoint settings; this file never contains API keys."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from ai_eda.config import PROJECT_ROOT

SETTINGS_FILE = PROJECT_ROOT / ".model_settings.json"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com"
_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")


def _validated(model_name: str, base_url: str) -> dict[str, str]:
    model = str(model_name or "").strip()
    url = str(base_url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if not _MODEL_RE.fullmatch(model):
        raise ValueError("模型名称不能为空，且只能包含字母、数字、点、下划线、冒号、斜线或连字符。")
    if len(url) > 512 or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Base URL 必须是有效的 HTTP 或 HTTPS 服务地址。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Base URL 不能包含用户名、密码、查询参数或片段。")
    return {"model": model, "base_url": url}


def load_model_settings() -> dict[str, str]:
    if SETTINGS_FILE.is_file():
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _validated(data.get("model"), data.get("base_url"))
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass
    model = os.getenv("AI_EDA_MODEL", DEFAULT_MODEL)
    base_url = os.getenv("AI_EDA_BASE_URL", DEFAULT_BASE_URL)
    return _validated(model, base_url)


def save_model_settings(model_name: str, base_url: str) -> dict[str, str]:
    values = _validated(model_name, base_url)
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".model_settings.", dir=str(SETTINGS_FILE.parent), text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(values, handle, ensure_ascii=False, indent=2)
            handle.write(chr(10))
        os.replace(temp_name, SETTINGS_FILE)
        os.chmod(SETTINGS_FILE, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return values
