#!/usr/bin/env bash
# 启动智能口播剪辑网页。默认只在本机可访问（127.0.0.1:8600）。
# 换地址/端口：HOST=0.0.0.0 PORT=8600 ./run.sh （0.0.0.0 = 外网可直接访问，目前没有登录保护）
cd "$(dirname "$0")"
exec .venv/bin/python -m uvicorn app.main:app --app-dir backend \
  --host "${HOST:-127.0.0.1}" --port "${PORT:-8600}" --log-level warning
