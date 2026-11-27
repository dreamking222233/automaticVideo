"""项目配置：密钥从项目根目录的 .env 读取。"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

VOLC_SPEECH_API_KEY = os.getenv("VOLC_SPEECH_API_KEY", "")
ARK_API_KEY = os.getenv("ARK_API_KEY", "")
ARK_MODEL = os.getenv("ARK_MODEL", "doubao-seed-2-1-pro-260915")
ARK_BASE_URL = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
ACCESS_PASSWORD = os.getenv("ACCESS_PASSWORD", "").strip()
