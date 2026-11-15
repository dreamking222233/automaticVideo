"""火山方舟·豆包大模型（Chat Completions 接口）。"""
from __future__ import annotations

import json
import time

import httpx

from .. import config


class LlmError(RuntimeError):
    pass


def chat_json(
    system: str,
    user: str,
    schema: dict,
    *,
    schema_name: str = "result",
    thinking: bool = True,
    model: str | None = None,
    timeout: float = 600.0,
) -> tuple[dict, dict]:
    """按 JSON Schema 约束输出，返回 (解析后的结果, 用量信息)。"""
    if not config.ARK_API_KEY:
        raise LlmError("没有配置 ARK_API_KEY（见项目根目录 .env）")
    body = {
        "model": model or config.ARK_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "thinking": {"type": "enabled" if thinking else "disabled"},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        },
    }
    last: Exception | None = None
    for attempt in range(3):
        try:
            r = httpx.post(
                config.ARK_BASE_URL + "/chat/completions",
                headers={"Authorization": "Bearer " + config.ARK_API_KEY},
                json=body,
                timeout=timeout,
            )
        except httpx.TransportError as e:
            last = e
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            last = LlmError(f"HTTP {r.status_code}: {r.text[:200]}")
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code != 200:
            raise LlmError(f"HTTP {r.status_code}: {r.text[:500]}")
        j = r.json()
        choice = j["choices"][0]
        content = choice["message"].get("content") or ""
        if choice.get("finish_reason") == "length":
            raise LlmError("模型输出被截断（长度超限）")
        try:
            return json.loads(content), j.get("usage", {})
        except json.JSONDecodeError as e:
            last = LlmError(f"模型输出不是合法 JSON：{e}; 开头: {content[:200]}")
    raise LlmError(str(last))
