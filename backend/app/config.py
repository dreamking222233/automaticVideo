"""项目配置：密钥从项目根目录的 .env 读取。"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

VOLC_SPEECH_API_KEY = os.getenv("VOLC_SPEECH_API_KEY", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip()
ARK_API_KEY = os.getenv("ARK_API_KEY", "")
ARK_MODEL = os.getenv("ARK_MODEL", "deepseek-v4-1-flash-261017").strip()
ARK_REASONING_EFFORT = os.getenv("ARK_REASONING_EFFORT", "high").strip()
ARK_FALLBACK_MODEL = os.getenv("ARK_FALLBACK_MODEL", "doubao-seed-2-1-pro-260915").strip()
ARK_BASE_URL = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
ACCESS_PASSWORD = os.getenv("ACCESS_PASSWORD", "").strip()
BAIDU_OCR_API_KEY = os.getenv("BAIDU_OCR_API_KEY", "").strip()
BAIDU_OCR_SECRET_KEY = os.getenv("BAIDU_OCR_SECRET_KEY", "").strip()

COS_SECRET_ID = os.getenv("COS_SECRET_ID", "").strip()
COS_SECRET_KEY = os.getenv("COS_SECRET_KEY", "").strip()
COS_REGION = os.getenv("COS_REGION", "").strip()
COS_BUCKET = os.getenv("COS_BUCKET", "").strip()
NGINX_ACCEL_PREFIX = os.getenv("NGINX_ACCEL_PREFIX", "").strip()
