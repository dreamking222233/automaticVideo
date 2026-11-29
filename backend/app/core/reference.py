"""标准示范音视频分析：从老师上传的示范音频/视频中提取权威台词、拟声词以及道具/停顿节奏锚点。"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path

import numpy as np

from .. import config
from ..providers import ark_llm, volc_asr
from . import overview, rhythm, script_align
from .cutlist import Energy
from .units import Unit, build_units

logger = logging.getLogger("koubo.reference")

# 同时支持纯音频（含 iPhone 语音备忘录 .m4a / .caf）与示范视频
REF_EXTS = {
    ".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac", ".opus", ".caf",
    ".mov", ".mp4", ".m4v", ".webm",
}

_REF_SCRIPT_SYSTEM = """你在整理少儿主持课/讲故事课程的【老师标准示范稿】。
你会拿到老师亲口录制的标准示范音频转写文本（权威内容来源），以及可选的学生朗读转写（仅用于核对极少数语音识别同音错别字）。

请按以下要求整理出标准示范稿：
1. 以老师的示范内容和顺序为唯一标准，逐句输出，一句一条，带合理标点。
2. 必须完整保留老师示范里的拟声词、象声词、吹气/喷嚏/感叹词（如"呼""阿嚏""呦""咦""嗯""哎呀"等），它们是表演的重要组成部分。
3. 仅剔除录音开头或结尾明显不属于正文表演的录制口令或试音闲话（如"开始""好了""试一下"）。
4. 语音识别若有明显同音错字，可结合上下文与学生转写修正为标准汉字，不得删改或调换老师原有台词。"""

_REF_SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {"sentences": {"type": "array", "items": {"type": "string"}}},
    "required": ["sentences"],
    "additionalProperties": False,
}


class ReferenceError(RuntimeError):
    pass


def probe_audio(src: str | Path) -> dict:
    """读取示范音视频的音轨信息与总时长，不要求存在视频轨。"""
    src = Path(src)
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=index,codec_type,codec_name,duration,channels",
            "-of", "json", str(src),
        ],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise ReferenceError(f"无法读取示范音视频信息：{r.stderr[-300:]}")
    d = json.loads(r.stdout or "{}")
    a = next(
        (s for s in d.get("streams", []) if s.get("codec_type") == "audio" and s.get("codec_name") not in (None, "unknown")),
        None,
    )
    if a is None:
        raise ReferenceError("示范文件里没有检测到可用的音频轨")
    raw_dur = (d.get("format") or {}).get("duration") or a.get("duration") or 0
    try:
        duration = float(raw_dur)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "duration": round(duration, 3),
        "audio_index": int(a["index"]),
        "audio_channels": int(a.get("channels") or 1),
    }


def extract_ref_units(raw_asr: dict) -> list[Unit]:
    """整理示范 ASR 结果为片段列表，并将所有分句统一归为主示范人，避免角色变声被拆成旁人。"""
    norm = volc_asr.normalize(raw_asr)
    for u in norm.get("utterances") or []:
        u["speaker"] = "ref"
    return build_units(norm)


def _fallback_split_units(ref_units: list[Unit]) -> list[str]:
    text = "".join(u.text for u in ref_units).strip()
    if not text:
        return []
    parts = re.split(r"(?<=[。！？!?])|\n+", text)
    return [p.strip() for p in parts if p and p.strip()]


def infer_script_from_reference(
    ref_units: list[Unit],
    student_units: list[list[Unit]] | None = None,
) -> tuple[list[str], dict]:
    """根据老师示范转写还原权威标准稿；若大模型不可用则降级为按句号切分示范原文。"""
    ref_text = "\n".join(f"[{u.start:.1f}-{u.end:.1f}] {u.text}" for u in ref_units)
    parts = [f"===== 老师标准示范（唯一内容权威） =====\n{ref_text}"]
    if student_units:
        # 只附前 2 条学生转写作为同音字参考，控制上下文体积并避免覆盖示范权威
        for idx, stu in enumerate(student_units[:2]):
            parts.append(f"===== 学生同音字参考 {idx + 1} =====\n" + "".join(u.text for u in stu))
    try:
        out, usage = ark_llm.chat_json(
            _REF_SCRIPT_SYSTEM,
            "\n\n".join(parts),
            _REF_SCRIPT_SCHEMA,
            schema_name="ref_script",
            reasoning_effort=config.ARK_REASONING_EFFORT,
        )
        sents = [s.strip() for s in out.get("sentences", []) if s and s.strip()]
        if sents:
            return sents, usage
    except Exception as e:
        logger.warning("调用大模型整理示范稿件失败，降级使用示范原始分句 err=%s", e)
    return _fallback_split_units(ref_units), {}


def analyze_reference_profile(
    ref_units: list[Unit],
    audio_x: np.ndarray,
    sentences: list[str],
) -> dict:
    """提取示范音视频的逐字节奏基准、首尾前奏余韵、道具/吹气声响锚点，以及句级 AI 提示信息。"""
    if not ref_units or not sentences:
        return {
            "pause_norms": {},
            "sound_anchors": [],
            "sentence_notes": {},
            "head_lead": None,
            "head_has_event": False,
            "tail_lead": None,
            "tail_has_event": False,
        }

    script_clean = script_align.clean("".join(sentences))
    keep_all = [True] * len(ref_units)
    gaps = rhythm.video_gaps(ref_units, keep_all, script_clean)
    pause_norms: dict[str, float] = {}
    for g in gaps:
        # 相同位置若因重复只取最后一个自然间隔
        pause_norms[str(g.pos)] = round(g.gap, 3)

    ranges = overview.sentence_ranges(sentences)

    def _sent_of_pos(pos: int) -> int:
        return next((i for i, (a, b) in enumerate(ranges) if a <= pos < b), max(0, len(ranges) - 1))

    energy = Energy.from_audio(audio_x)
    ref_dur = len(audio_x) / 16000.0
    gap_by_unit = {g.unit_before: g for g in gaps if g.unit_before != g.unit_after}

    sound_anchors: list[dict] = []
    sent_hints: dict[int, list[str]] = {}

    # 提取片头（0 -> 首词开口）与片尾（末词结束 -> 文件末尾）的道具声响/动作前奏锚点
    head_gap = max(0.0, float(ref_units[0].start))
    head_events = energy.detect_events(0.0, head_gap, pad_guard=0.04)
    head_has_event = bool(head_events)
    head_lead = round(head_gap, 3) if (head_has_event or head_gap >= 1.0) else None
    if head_has_event:
        sent_hints.setdefault(0, []).append(
            f"示范在开场前保留了约 {head_gap:.1f}s 的道具/开场声响"
        )

    tail_gap = max(0.0, ref_dur - float(ref_units[-1].end))
    tail_events = energy.detect_events(float(ref_units[-1].end), ref_dur, pad_guard=0.04)
    tail_has_event = bool(tail_events)
    tail_lead = round(tail_gap, 3) if (tail_has_event or tail_gap >= 0.8) else None

    for u_prev, u_next in zip(ref_units, ref_units[1:]):
        gap_dur = max(0.0, u_next.start - u_prev.end)
        if gap_dur < 0.5:
            continue
        events = energy.detect_events(u_prev.end, u_next.start)
        if not events and gap_dur < 1.0:
            continue
        g = gap_by_unit.get(u_prev.id)
        pos = g.pos if g is not None else None
        s_idx = _sent_of_pos(pos) if pos is not None else None
        ev_dur = round(sum(e - s for s, e in events), 2) if events else 0.0
        if pos is not None:
            pause_norms[str(pos)] = round(max(float(pause_norms.get(str(pos), 0.0)), gap_dur), 3)
            sound_anchors.append({
                "pos": pos,
                "gap": round(gap_dur, 2),
                "has_event": bool(events),
                "event_dur": ev_dur,
                "sentence_idx": s_idx,
                "snippet": u_prev.text[-12:],
            })
        if s_idx is not None:
            if events:
                sent_hints.setdefault(s_idx, []).append(
                    f"示范在本句后保留了约 {gap_dur:.1f}s 的道具/拟声表演声响（请勿误删该处的拟声词或气口）"
                )
            elif gap_dur >= 1.2:
                sent_hints.setdefault(s_idx, []).append(
                    f"示范在本句后有约 {gap_dur:.1f}s 表演停顿"
                )

    sentence_notes = {str(k): "；".join(dict.fromkeys(v)) for k, v in sent_hints.items()}
    return {
        "pause_norms": pause_norms,
        "sound_anchors": sound_anchors,
        "sentence_notes": sentence_notes,
        "head_lead": head_lead,
        "head_has_event": head_has_event,
        "tail_lead": tail_lead,
        "tail_has_event": tail_has_event,
    }


def merge_norms_with_reference(
    student_norms: dict[int, float],
    ref_profile: dict | None,
) -> tuple[dict[int, float], dict[int, float]]:
    """合并学生全班基准与老师示范基准，返回 (合并后的位置基准 norms, 位置容忍度 pos_margins)。"""
    if not ref_profile:
        return dict(student_norms), {}

    merged: dict[int, float] = dict(student_norms)
    pos_margins: dict[int, float] = {}

    ref_norms = {int(k): float(v) for k, v in (ref_profile.get("pause_norms") or {}).items()}
    for pos, gap in ref_norms.items():
        if pos not in merged:
            merged[pos] = gap

    for anchor in ref_profile.get("sound_anchors") or []:
        pos = int(anchor["pos"])
        gap = float(anchor.get("gap") or 0.0)
        has_event = bool(anchor.get("has_event"))
        merged[pos] = max(merged.get(pos, 0.0), gap)
        extra_margin = max(1.2, gap * 0.5) if has_event else max(0.8, gap * 0.35)
        for p in range(max(0, pos - 2), pos + 3):
            pos_margins[p] = max(pos_margins.get(p, 0.0), extra_margin)
            # 若邻域已有基准且低于示范音效时长，则同步兜底，防止邻字对齐偏移引发误切
            if p in merged and has_event:
                merged[p] = max(merged[p], gap)

    return merged, pos_margins
