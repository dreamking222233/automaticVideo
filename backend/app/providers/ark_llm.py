"""火山方舟大模型客户端（Chat Completions 接口），支持别名解析、思考等级控制与重试降级。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

import httpx

from .. import config

logger = logging.getLogger("koubo.ark_llm")

# 常见模型简称到火山方舟官方模型 ID 的映射，避免配置别名导致 404
MODEL_ALIASES: dict[str, str] = {
    "deepseek-v4.1-flash": "deepseek-v4-1-flash-261017",
    "deepseek-v4-1-flash": "deepseek-v4-1-flash-261017",
    "deepseek-flash": "deepseek-v4-1-flash-261017",
    "doubao-seed-2.1-pro": "doubao-seed-2-1-pro-260915",
    "doubao-seed-2-1-pro": "doubao-seed-2-1-pro-260915",
}

_VALID_EFFORTS = {"minimal", "low", "medium", "high"}
# 主模型返回 404/403（未开通或无权限）时的短暂熔断时长，开通后 60 秒内即可自动切回，无需重启服务
_UNAVAILABLE_TTL_SEC = 60.0

_state_lock = threading.Lock()
_unavailable_until: dict[str, float] = {}
_json_object_only_models: set[str] = set()
_no_reasoning_effort_models: set[str] = set()
_http_client: httpx.Client | None = None


class LlmError(RuntimeError):
    pass


def resolve_model(name: str | None) -> str:
    """将模型名称或别名统一解析为方舟模型 ID。"""
    raw = (name or "").strip()
    if not raw:
        return ""
    return MODEL_ALIASES.get(raw.lower(), raw)


def _get_client() -> httpx.Client:
    """获取进程内复用的 HTTP 连接池，减少并发调用时的 TLS 握手抖动。"""
    global _http_client
    with _state_lock:
        if _http_client is None or _http_client.is_closed:
            _http_client = httpx.Client(
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
        return _http_client


def _normalize_effort(effort: str | None, thinking: bool) -> str | None:
    if not thinking:
        return None
    val = (effort or config.ARK_REASONING_EFFORT or "high").strip().lower()
    return val if val in _VALID_EFFORTS else "high"


def _cap_fallback_effort(effort: str | None, thinking: bool) -> str | None:
    """降级模型思考等级封顶：避免豆包 Pro 在默认不封顶思考下耗时过长。"""
    if not thinking:
        return None
    if effort == "high":
        return "medium"
    return "low"


def _parse_json_content(content: str) -> dict:
    """解析模型返回的 JSON 文本，兼容 Markdown 代码块包裹或前后附带说明字符的情况。"""
    text = (content or "").strip()
    if not text:
        raise json.JSONDecodeError("空响应", text, 0)

    # 剥离 ```json ... ``` 或 ``` ... ``` 包裹
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*\n?", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\n?```\s*$", "", text).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise
        parsed = json.loads(text[start : end + 1])

    if not isinstance(parsed, dict):
        raise json.JSONDecodeError("JSON 根节点不是对象", text, 0)
    return parsed


def _build_body(
    model_id: str,
    system: str,
    user: str,
    schema: dict,
    schema_name: str,
    thinking: bool,
    effort: str | None,
    use_json_object: bool,
    use_effort: bool,
) -> dict:
    sys_prompt = system
    if use_json_object:
        # json_object 模式下显式注入 Schema 约束，确保返回字段名与类型一致
        schema_str = json.dumps(schema, ensure_ascii=False)
        sys_prompt = (
            f"{system}\n\n"
            "请严格只输出合法的 JSON 对象（不要包含 Markdown 代码块），字段结构必须符合以下 JSON Schema：\n"
            f"{schema_str}"
        )
        response_format: dict = {"type": "json_object"}
    else:
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        }

    body: dict = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user},
        ],
        "thinking": {"type": "enabled" if thinking else "disabled"},
        "response_format": response_format,
    }
    if thinking and effort and use_effort:
        body["reasoning_effort"] = effort
    return body


def _call_model(
    target_model: str,
    target_effort: str | None,
    system: str,
    user: str,
    schema: dict,
    *,
    schema_name: str,
    thinking: bool,
    timeout: float,
    downgraded: bool,
) -> tuple[dict, dict]:
    """对单个目标模型执行带自适应兼容性修正与重试的请求。"""
    headers = {"Authorization": "Bearer " + config.ARK_API_KEY}
    url = config.ARK_BASE_URL.rstrip("/") + "/chat/completions"
    client = _get_client()

    last_err: Exception | None = None
    attempt = 0
    compat_adjustments = 0

    while attempt < 3:
        with _state_lock:
            use_json_object = target_model in _json_object_only_models
            use_effort = (target_effort is not None) and (target_model not in _no_reasoning_effort_models)

        body = _build_body(
            target_model,
            system,
            user,
            schema,
            schema_name,
            thinking,
            target_effort,
            use_json_object=use_json_object,
            use_effort=use_effort,
        )
        t0 = time.monotonic()
        try:
            r = client.post(url, headers=headers, json=body, timeout=timeout)
        except httpx.TransportError as e:
            last_err = LlmError(f"网络传输异常 ({target_model}): {e}")
            logger.warning(
                "LLM 请求传输失败 model=%s effort=%s attempt=%d err=%s",
                target_model, target_effort, attempt + 1, e,
            )
            attempt += 1
            if attempt < 3:
                time.sleep(3 * attempt)
            continue

        elapsed = time.monotonic() - t0

        # 404 / 403 通常是模型未开通或无权限：缓存短暂熔断窗口，立刻触发降级
        if r.status_code in (403, 404):
            with _state_lock:
                _unavailable_until[target_model] = time.monotonic() + _UNAVAILABLE_TTL_SEC
            logger.warning(
                "模型不可用，已标记 %ds 冷却并尝试降级 model=%s status=%d detail=%s",
                int(_UNAVAILABLE_TTL_SEC), target_model, r.status_code, r.text[:300],
            )
            raise LlmError(f"HTTP {r.status_code} ({target_model}): {r.text[:500]}")

        # 400 参数兼容处理：自动退化 reasoning_effort 或切换为 json_object 模式（不计入瞬态重试次数）
        if r.status_code == 400 and compat_adjustments < 2:
            err_lower = r.text.lower()
            adjusted = False
            if use_effort and "reasoning_effort" in err_lower:
                with _state_lock:
                    _no_reasoning_effort_models.add(target_model)
                logger.info("模型不支持 reasoning_effort，已切换为默认思考参数 model=%s", target_model)
                adjusted = True
            elif not use_json_object and (
                "json_schema" in err_lower
                or "response_format" in err_lower
                or "structured" in err_lower
                or "schema" in err_lower
                or compat_adjustments == 0
            ):
                with _state_lock:
                    _json_object_only_models.add(target_model)
                logger.info("模型不支持 strict json_schema，已切换为 json_object 模式 model=%s", target_model)
                adjusted = True

            if adjusted:
                compat_adjustments += 1
                continue

        if r.status_code in (429, 500, 502, 503, 504):
            last_err = LlmError(f"HTTP {r.status_code} ({target_model}): {r.text[:200]}")
            logger.warning(
                "LLM 服务端瞬态错误 model=%s status=%d attempt=%d elapsed=%.2fs",
                target_model, r.status_code, attempt + 1, elapsed,
            )
            attempt += 1
            if attempt < 3:
                time.sleep(5 * attempt)
            continue

        if r.status_code != 200:
            raise LlmError(f"HTTP {r.status_code} ({target_model}): {r.text[:500]}")

        try:
            j = r.json()
            choice = j["choices"][0]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, ValueError) as e:
            last_err = LlmError(f"响应结构异常 ({target_model}): {e}; 原文: {r.text[:200]}")
            attempt += 1
            if attempt < 3:
                time.sleep(2 * attempt)
            continue

        if choice.get("finish_reason") == "length":
            raise LlmError(f"模型输出被截断（长度超限）({target_model})")

        try:
            parsed = _parse_json_content(content)
        except json.JSONDecodeError as e:
            last_err = LlmError(f"模型输出不是合法 JSON ({target_model})：{e}; 开头: {content[:200]}")
            logger.warning(
                "LLM 输出 JSON 解析失败 model=%s attempt=%d elapsed=%.2fs head=%s",
                target_model, attempt + 1, elapsed, content[:160],
            )
            attempt += 1
            if attempt < 3:
                time.sleep(2 * attempt)
            continue

        usage = dict(j.get("usage") or {})
        usage["model"] = target_model
        usage["downgraded"] = downgraded
        logger.info(
            "LLM 调用成功 schema=%s model=%s effort=%s downgraded=%s elapsed=%.2fs total_tokens=%s",
            schema_name, target_model, target_effort, downgraded, elapsed, usage.get("total_tokens"),
        )
        return parsed, usage

    raise LlmError(str(last_err or f"调用模型失败: {target_model}"))


def chat_json(
    system: str,
    user: str,
    schema: dict,
    *,
    schema_name: str = "result",
    thinking: bool = True,
    reasoning_effort: str | None = None,
    model: str | None = None,
    timeout: float = 300.0,
) -> tuple[dict, dict]:
    """按 JSON Schema 约束输出，支持思考等级设置与自动降级，返回 (解析后的结果, 用量信息)。"""
    if not config.ARK_API_KEY:
        raise LlmError("没有配置 ARK_API_KEY（见项目根目录 .env）")

    primary = resolve_model(model or config.ARK_MODEL)
    fallback = resolve_model(config.ARK_FALLBACK_MODEL)
    effort = _normalize_effort(reasoning_effort, thinking)

    candidates: list[tuple[str, str | None, bool]] = []
    now = time.monotonic()
    with _state_lock:
        primary_blocked = _unavailable_until.get(primary, 0.0) > now

    if not primary_blocked or not fallback or fallback == primary:
        candidates.append((primary, effort, False))

    if fallback and fallback != primary:
        candidates.append((fallback, _cap_fallback_effort(effort, thinking), True))

    if primary_blocked and fallback and fallback != primary:
        logger.info("主模型仍在不可用冷却期，本次直接使用备用模型 primary=%s fallback=%s", primary, fallback)

    last_err: Exception | None = None
    for idx, (target_model, target_effort, is_downgraded) in enumerate(candidates):
        try:
            return _call_model(
                target_model,
                target_effort,
                system,
                user,
                schema,
                schema_name=schema_name,
                thinking=thinking,
                timeout=timeout,
                downgraded=is_downgraded,
            )
        except LlmError as e:
            last_err = e
            if idx + 1 < len(candidates):
                next_model = candidates[idx + 1][0]
                logger.warning("主模型调用失败，触发自动降级 from=%s to=%s err=%s", target_model, next_model, e)
                continue
            raise

    raise LlmError(str(last_err or "模型调用失败"))
