"""火山引擎·豆包录音文件识别模型 2.0（标准版 submit/query）。

一次调用拿到：全文、分句、每个字的起止时间、说话人编号。
音频以 base64 直接放在请求里（实测标准版支持 audio.data，不需要公网链接）。
"""
from __future__ import annotations

import base64
import time
import uuid
from pathlib import Path

import httpx

from .. import config

SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
RESOURCE_ID = "volc.seedasr.auc"

OK, PROCESSING, QUEUED, SILENT = "20000000", "20000001", "20000002", "20000003"


class AsrError(RuntimeError):
    pass


def _headers(request_id: str) -> dict[str, str]:
    if not config.VOLC_SPEECH_API_KEY:
        raise AsrError("没有配置 VOLC_SPEECH_API_KEY（见项目根目录 .env）")
    return {
        "X-Api-Key": config.VOLC_SPEECH_API_KEY,
        "X-Api-Resource-Id": RESOURCE_ID,
        "X-Api-Request-Id": request_id,
        "X-Api-Sequence": "-1",
    }


def _post(client: httpx.Client, url: str, request_id: str, body: dict) -> httpx.Response:
    last: Exception | None = None
    for attempt in range(3):
        try:
            return client.post(url, headers=_headers(request_id), json=body)
        except httpx.TransportError as e:  # 网络抖动重试
            last = e
            time.sleep(2 * (attempt + 1))
    raise AsrError(f"网络错误：{last}")


def transcribe_raw(
    audio_path: str | Path,
    *,
    hotwords: list[str] | None = None,
    speaker_info: bool = True,
    timeout: float = 600.0,
) -> dict:
    """提交识别并轮询到完成，返回接口的原始 JSON。"""
    audio_path = Path(audio_path)
    request: dict = {
        "model_name": "bigmodel",
        "enable_itn": False,  # 保留口语形式，方便和稿子逐字对照
        "enable_punc": True,
        "enable_ddc": False,  # 语义顺滑会删掉重复和语气词——必须关
        "show_utterances": True,
        "enable_speaker_info": speaker_info,
    }
    if hotwords:
        import json

        request["corpus"] = {"context": json.dumps({"hotwords": [{"word": w} for w in hotwords]}, ensure_ascii=False)}
    body = {
        "user": {"uid": "koubo"},
        "audio": {
            "data": base64.b64encode(audio_path.read_bytes()).decode(),
            "format": audio_path.suffix.lstrip(".").lower(),
        },
        "request": request,
    }
    request_id = str(uuid.uuid4())
    with httpx.Client(timeout=120) as client:
        r = _post(client, SUBMIT_URL, request_id, body)
        code = r.headers.get("x-api-status-code")
        if code != OK:
            raise AsrError(f"提交失败 {code}: {r.headers.get('x-api-message')} (logid={r.headers.get('x-tt-logid')})")
        deadline = time.time() + timeout
        delay = 1.0
        while time.time() < deadline:
            time.sleep(delay)
            delay = min(delay * 1.5, 5.0)
            q = _post(client, QUERY_URL, request_id, {})
            code = q.headers.get("x-api-status-code")
            if code in (PROCESSING, QUEUED):
                continue
            if code == SILENT:
                return {"audio_info": {}, "result": {"text": "", "utterances": []}}
            if code == OK:
                return q.json()
            raise AsrError(f"识别失败 {code}: {q.headers.get('x-api-message')} (logid={q.headers.get('x-tt-logid')})")
    raise AsrError(f"识别超时（{timeout:.0f}s）")


def normalize(raw: dict) -> dict:
    """把接口原始结果整理成统一结构（时间单位：秒）。"""
    result = raw.get("result") or {}
    utts = []
    for u in result.get("utterances") or []:
        words = [
            {"text": w["text"], "start": w["start_time"] / 1000, "end": w["end_time"] / 1000}
            for w in u.get("words") or []
            if w.get("text")
        ]
        utts.append(
            {
                "start": u["start_time"] / 1000,
                "end": u["end_time"] / 1000,
                "text": u.get("text", ""),
                "speaker": str((u.get("additions") or {}).get("speaker", "")),
                "words": words,
            }
        )
    return {
        "duration": (raw.get("audio_info") or {}).get("duration", 0) / 1000,
        "text": result.get("text", ""),
        "utterances": utts,
    }


def transcribe(audio_path: str | Path, **kw) -> dict:
    return normalize(transcribe_raw(audio_path, **kw))
