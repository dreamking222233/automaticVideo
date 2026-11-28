"""大模型统一客户端：优先直连 DeepSeek 官方接口，支持思考等级设置、JSON 自适应与双平台容灾降级。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass

import httpx

from .. import config

logger = logging.getLogger("koubo.ark_llm")

# 常见模型简称映射（火山方舟 / DeepSeek 官方模型标识兼容）
MODEL_ALIASES: dict[str, str] = {
    "deepseek-v4.1-flash": "deepseek-v4-1-flash-261017",
    "deepseek-v4-1-flash": "deepseek-v4-1-flash-261017",
    "doubao-seed-2.1-pro": "doubao-seed-2-1-pro-260915",
    "doubao-seed-2-1-pro": "doubao-seed-2-1-pro-260915",
}

_DEEPSEEK_OFFICIAL_MODELS = {"deepseek-flash", "deepseek-v4-pro"}
_VALID_EFFORTS = {"minimal", "low", "medium", "high"}
# 主通道返回 401/402/403/404（认证、欠费、未开通）时的短暂熔断窗口，恢复或充值后 60 秒内自动切回
_UNAVAILABLE_TTL_SEC = 60.0

_state_lock = threading.Lock()
_unavailable_until: dict[str, float] = {}
_json_object_only_models: set[str] = set()
_no_reasoning_effort_models: set[str] = set()
_http_client: httpx.Client | None = None


class LlmError(RuntimeError):
    pass


@dataclass(frozen=True)
class _Candidate:
    provider: str
    base_url: str
    api_key: str
    model_id: str
    effort: str | None
    prefer_json_object: bool
    downgraded: bool

    @property
    def cache_key(self) -> str:
        return f"{self.provider}:{self.model_id}"


def resolve_model(name: str | None) -> str:
    """将模型名称或别名统一解析为标准模型 ID。"""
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
    """备用模型思考等级封顶：防止豆包 Pro 在高思考下耗时过长甚至超时。"""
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
        # json_object 模式下显式注入 Schema 约束，确保输出字段名与类型严格一致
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


def _call_candidate(
    cand: _Candidate,
    system: str,
    user: str,
    schema: dict,
    *,
    schema_name: str,
    thinking: bool,
    timeout: float,
) -> tuple[dict, dict]:
    """对单个模型通道执行带自适应参数兼容与重试的请求。"""
    headers = {"Authorization": "Bearer " + cand.api_key}
    url = cand.base_url.rstrip("/") + "/chat/completions"
    client = _get_client()
    cache_key = cand.cache_key

    last_err: Exception | None = None
    attempt = 0
    compat_adjustments = 0

    while attempt < 3:
        with _state_lock:
            use_json_object = cand.prefer_json_object or (cache_key in _json_object_only_models)
            use_effort = (cand.effort is not None) and (cache_key not in _no_reasoning_effort_models)

        body = _build_body(
            cand.model_id,
            system,
            user,
            schema,
            schema_name,
            thinking,
            cand.effort,
            use_json_object=use_json_object,
            use_effort=use_effort,
        )
        t0 = time.monotonic()
        try:
            r = client.post(url, headers=headers, json=body, timeout=timeout)
        except httpx.TransportError as e:
            last_err = LlmError(f"网络传输异常 ({cand.provider}:{cand.model_id}): {e}")
            logger.warning(
                "LLM 请求传输失败 provider=%s model=%s effort=%s attempt=%d err=%s",
                cand.provider, cand.model_id, cand.effort, attempt + 1, e,
            )
            attempt += 1
            if attempt < 3:
                time.sleep(3 * attempt)
            continue

        elapsed = time.monotonic() - t0

        # 401/402/403/404 对应鉴权失败、余额不足、无权限或未开通：立即记录 60s 熔断并切换到备用模型
        if r.status_code in (401, 402, 403, 404):
            with _state_lock:
                _unavailable_until[cache_key] = time.monotonic() + _UNAVAILABLE_TTL_SEC
            logger.warning(
                "模型通道不可用，已标记 %ds 冷却并准备降级 provider=%s model=%s status=%d detail=%s",
                int(_UNAVAILABLE_TTL_SEC), cand.provider, cand.model_id, r.status_code, r.text[:300],
            )
            raise LlmError(f"HTTP {r.status_code} ({cand.provider}:{cand.model_id}): {r.text[:500]}")

        # 400 参数兼容处理：自动跳过不支持的 reasoning_effort 或退化为 json_object（不消耗重试次数）
        if r.status_code == 400 and compat_adjustments < 2:
            err_lower = r.text.lower()
            adjusted = False
            if use_effort and "reasoning_effort" in err_lower:
                with _state_lock:
                    _no_reasoning_effort_models.add(cache_key)
                logger.info("模型不支持 reasoning_effort，自动改用默认思考参数 key=%s", cache_key)
                adjusted = True
            elif not use_json_object and (
                "json_schema" in err_lower
                or "response_format" in err_lower
                or "structured" in err_lower
                or "schema" in err_lower
                or compat_adjustments == 0
            ):
                with _state_lock:
                    _json_object_only_models.add(cache_key)
                logger.info("模型不支持 strict json_schema，自动退化为 json_object 模式 key=%s", cache_key)
                adjusted = True

            if adjusted:
                compat_adjustments += 1
                continue

        if r.status_code in (429, 500, 502, 503, 504):
            last_err = LlmError(f"HTTP {r.status_code} ({cand.provider}:{cand.model_id}): {r.text[:200]}")
            logger.warning(
                "LLM 服务端瞬态错误 provider=%s model=%s status=%d attempt=%d elapsed=%.2fs",
                cand.provider, cand.model_id, r.status_code, attempt + 1, elapsed,
            )
            attempt += 1
            if attempt < 3:
                time.sleep(5 * attempt)
            continue

        if r.status_code != 200:
            raise LlmError(f"HTTP {r.status_code} ({cand.provider}:{cand.model_id}): {r.text[:500]}")

        try:
            j = r.json()
            choice = j["choices"][0]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, ValueError) as e:
            last_err = LlmError(f"响应结构异常 ({cand.provider}:{cand.model_id}): {e}; 原文: {r.text[:200]}")
            attempt += 1
            if attempt < 3:
                time.sleep(2 * attempt)
            continue

        if choice.get("finish_reason") == "length":
            raise LlmError(f"模型输出被截断（长度超限）({cand.provider}:{cand.model_id})")

        try:
            parsed = _parse_json_content(content)
        except json.JSONDecodeError as e:
            last_err = LlmError(f"模型输出不是合法 JSON ({cand.provider}:{cand.model_id})：{e}; 开头: {content[:200]}")
            logger.warning(
                "LLM 输出 JSON 解析失败 provider=%s model=%s attempt=%d elapsed=%.2fs head=%s",
                cand.provider, cand.model_id, attempt + 1, elapsed, content[:160],
            )
            attempt += 1
            if attempt < 3:
                time.sleep(2 * attempt)
            continue

        usage = dict(j.get("usage") or {})
        usage["provider"] = cand.provider
        usage["model"] = cand.model_id
        usage["downgraded"] = cand.downgraded
        logger.info(
            "LLM 调用成功 schema=%s provider=%s model=%s effort=%s downgraded=%s elapsed=%.2fs total_tokens=%s",
            schema_name, cand.provider, cand.model_id, cand.effort, cand.downgraded, elapsed, usage.get("total_tokens"),
        )
        return parsed, usage

    raise LlmError(str(last_err or f"调用模型失败: {cand.provider}:{cand.model_id}"))


def _build_candidates(model: str | None, thinking: bool, reasoning_effort: str | None) -> list[_Candidate]:
    """根据当前配置组装主备通道清单：优先使用 DeepSeek 官方直连，失败自动切换到火山方舟备用。"""
    has_ds = bool(config.DEEPSEEK_API_KEY)
    has_ark = bool(config.ARK_API_KEY)
    if not has_ds and not has_ark:
        raise LlmError("没有配置 DEEPSEEK_API_KEY 或 ARK_API_KEY（见项目根目录 .env）")

    effort = _normalize_effort(reasoning_effort, thinking)
    fb_model = resolve_model(config.ARK_FALLBACK_MODEL or "doubao-seed-2-1-pro-260915")
    fb_effort = _cap_fallback_effort(effort, thinking)

    candidates: list[_Candidate] = []
    if model:
        explicit = resolve_model(model)
        if has_ds and (explicit.lower() in _DEEPSEEK_OFFICIAL_MODELS or not has_ark):
            candidates.append(
                _Candidate("deepseek", config.DEEPSEEK_BASE_URL, config.DEEPSEEK_API_KEY, explicit, effort, True, False)
            )
        else:
            candidates.append(
                _Candidate("ark", config.ARK_BASE_URL, config.ARK_API_KEY, explicit, effort, False, False)
            )
        if has_ark and fb_model and (candidates[0].provider != "ark" or fb_model != explicit):
            candidates.append(
                _Candidate("ark", config.ARK_BASE_URL, config.ARK_API_KEY, fb_model, fb_effort, False, True)
            )
    elif has_ds:
        ds_model = resolve_model(config.DEEPSEEK_MODEL or "deepseek-flash")
        # DeepSeek 官方目前不支持 response_format=json_schema，直接启用 json_object 省去 400 往返
        candidates.append(
            _Candidate("deepseek", config.DEEPSEEK_BASE_URL, config.DEEPSEEK_API_KEY, ds_model, effort, True, False)
        )
        if has_ark and fb_model:
            candidates.append(
                _Candidate("ark", config.ARK_BASE_URL, config.ARK_API_KEY, fb_model, fb_effort, False, True)
            )
    else:
        ark_primary = resolve_model(config.ARK_MODEL)
        candidates.append(
            _Candidate("ark", config.ARK_BASE_URL, config.ARK_API_KEY, ark_primary, effort, False, False)
        )
        if fb_model and fb_model != ark_primary:
            candidates.append(
                _Candidate("ark", config.ARK_BASE_URL, config.ARK_API_KEY, fb_model, fb_effort, False, True)
            )

    now = time.monotonic()
    with _state_lock:
        primary_blocked = len(candidates) > 1 and (_unavailable_until.get(candidates[0].cache_key, 0.0) > now)

    if primary_blocked:
        logger.info(
            "主通道仍在冷却期，本次直接使用备用通道 primary=%s fallback=%s",
            candidates[0].cache_key, candidates[1].cache_key,
        )
        return candidates[1:]
    return candidates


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
    """按 JSON Schema 约束输出，支持思考等级设置、JSON 自适应与跨平台自动降级。"""
    candidates = _build_candidates(model, thinking, reasoning_effort)
    last_err: Exception | None = None
    for idx, cand in enumerate(candidates):
        try:
            return _call_candidate(
                cand,
                system,
                user,
                schema,
                schema_name=schema_name,
                thinking=thinking,
                timeout=timeout,
            )
        except LlmError as e:
            last_err = e
            if idx + 1 < len(candidates):
                nxt = candidates[idx + 1]
                logger.warning(
                    "主通道调用失败，触发自动降级 from=%s to=%s err=%s",
                    cand.cache_key, nxt.cache_key, e,
                )
                continue
            raise

    raise LlmError(str(last_err or "模型调用失败"))
