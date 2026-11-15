"""把「保留哪些片段」变成精确的时间区间（剪辑表）。

刀口规则来自对用户 203 处手动刀口的统计：
- 出点：上一个字的声音结束后约 0.24s
- 入点：下一个字的声音开始前约 0.18s
- 成品开头留约 0.32s、结尾留约 0.42s
声音的起止用音频能量来定（比语音识别给的字时间更准）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .units import Unit

SR = 16000
FRAME = 320  # 20ms
PAD_OUT = 0.24
PAD_IN = 0.18
PAD_HEAD = 0.32
PAD_TAIL = 0.42
SEARCH = 0.30  # 在识别给的时间附近多大范围内找真实的声音起止


@dataclass
class Energy:
    """整条音频的逐帧响度，以及「够响 = 近讲人声」的判定"""

    db: np.ndarray
    loud: np.ndarray

    @classmethod
    def from_audio(cls, x: np.ndarray) -> "Energy":
        n = len(x) // FRAME
        e = (x[: n * FRAME].astype(np.float64).reshape(n, FRAME) ** 2).mean(1)
        db = 10 * np.log10(e + 1e-10)
        loud = db > np.percentile(db, 90) - 18
        return cls(db, loud)

    def onset(self, t: float, lo: float, hi: float) -> float:
        """在 [lo, hi] 内找离 t 最近的「由静变响」的时刻；找不到就返回 t"""
        a, b = max(0, int(lo * SR / FRAME)), min(len(self.loud) - 1, int(hi * SR / FRAME))
        cands = [i for i in range(max(a, 1), b + 1) if self.loud[i] and not self.loud[i - 1]]
        if a == 0 and b >= 0 and self.loud[0]:
            cands.append(0)
        if not cands:
            return t
        return min(cands, key=lambda i: abs(i * FRAME / SR - t)) * FRAME / SR

    def offset(self, t: float, lo: float, hi: float) -> float:
        """在 [lo, hi] 内找离 t 最近的「由响变静」的时刻；找不到就返回 t"""
        a, b = max(0, int(lo * SR / FRAME)), min(len(self.loud) - 1, int(hi * SR / FRAME))
        cands = [i + 1 for i in range(a, min(b, len(self.loud) - 2) + 1) if self.loud[i] and not self.loud[i + 1]]
        if not cands:
            return t
        return min(cands, key=lambda i: abs(i * FRAME / SR - t)) * FRAME / SR


TIGHTEN_OVER = 1.5  # 没有批内基准时：停顿超过它就收紧（用户手动剪辑里 >1.5s 的停顿 95% 都收紧了）
MARGIN = 0.5  # 有批内基准时：比同位置的正常停顿多出这么多才收紧
MIN_PAUSE = 0.35  # 收紧后至少留这么长
SPLICE_PAUSE = PAD_OUT + PAD_IN  # 接缝处的默认停顿
OUT_SHARE = PAD_OUT / SPLICE_PAUSE  # 停顿里分给出点一侧的比例
GUARD = 0.06  # 留白离相邻被剪声音至少这么远


def plan_cuts(
    units: list[Unit],
    keep: list[bool],
    energy: Energy,
    duration: float,
    *,
    pause_norms: dict[int, float] | None = None,
    tighten: bool = True,
    margin: float = MARGIN,
) -> tuple[list[dict], list[dict]]:
    """→ (保留的时间区间, 停顿处理记录)

    保留区间: [{start, end, unit_from, unit_to}]（原片时间，秒）
    停顿处理: [{kind: "收紧停顿"|"接缝", unit_before, unit_after, before, after, norm}]
    pause_norms: 片段编号 → 该片段之后的批内正常停顿（rhythm.unit_targets 的结果）
    """
    kept = [u for u in units if keep[u.id]]
    if not kept:
        return [], []
    pause_norms = pause_norms or {}

    def onset(u: Unit) -> float:
        prev_end = units[u.id - 1].end if u.id > 0 else 0.0
        return energy.onset(u.start, max(prev_end, u.start - SEARCH), u.start + SEARCH / 2)

    def offset(u: Unit) -> float:
        nxt = units[u.id + 1].start if u.id + 1 < len(units) else duration
        off = energy.offset(u.end, u.end - SEARCH / 2, min(nxt, u.end + SEARCH))
        return max(off, min(u.end, nxt))  # 尾音渐弱时能量会提前判"结束"，不早于识别给的结束时间

    def room_after(u: Unit, off: float) -> float:  # u 的声音结束后，到下一个片段开口前有多少静音可用
        nxt = units[u.id + 1].start if u.id + 1 < len(units) else duration
        return max(0.0, nxt - off - GUARD)

    def room_before(u: Unit, on: float) -> float:
        prev_end = units[u.id - 1].end if u.id > 0 else 0.0
        return max(0.0, on - prev_end - GUARD)

    first, last = kept[0], kept[-1]
    on0 = onset(first)
    start = on0 - min(PAD_HEAD, room_before(first, on0) if first.id > 0 else PAD_HEAD)
    spans = [{"start": max(0.0, start), "end": 0.0, "unit_from": first.id, "unit_to": first.id}]
    pauses: list[dict] = []
    for p, n in zip(kept, kept[1:]):
        off_p, on_n = offset(p), onset(n)
        norm = pause_norms.get(p.id)
        if n.id == p.id + 1:  # 相邻的两个保留片段：自然停顿
            silence = on_n - off_p
            limit = norm + margin if norm is not None else TIGHTEN_OVER
            target = max(norm, MIN_PAUSE) if norm is not None else SPLICE_PAUSE
            if not tighten or silence <= limit or silence <= target + 0.1:
                spans[-1]["unit_to"] = n.id
                continue
            out_pad, in_pad = target * OUT_SHARE, target * (1 - OUT_SHARE)
            pauses.append({"kind": "收紧停顿", "unit_before": p.id, "unit_after": n.id,
                           "before": round(silence, 2), "after": round(target, 2), "norm": norm})
        else:  # 中间有被剪掉的内容：接缝
            # 接缝处也按全班在这个位置的自然停顿来留，但不短于用户一贯的 0.42s
            target = max(norm, SPLICE_PAUSE) if norm is not None else SPLICE_PAUSE
            ro, ri = room_after(p, off_p), room_before(n, on_n)
            out_pad = min(target * OUT_SHARE, ro)
            in_pad = min(target - out_pad, ri)
            out_pad = min(target - in_pad, ro)  # 一侧不够，另一侧多给
            # 静音实在太少时也要留一点，避免贴着字下刀
            out_pad = max(out_pad, min(PAD_OUT, 0.65 * (ro + GUARD)))
            in_pad = max(in_pad, min(PAD_IN, 0.65 * (ri + GUARD)))
            pauses.append({"kind": "接缝", "unit_before": p.id, "unit_after": n.id,
                           "before": None, "after": round(out_pad + in_pad, 2), "norm": norm})
        spans[-1]["end"] = off_p + out_pad
        spans.append({"start": on_n - in_pad, "end": 0.0, "unit_from": n.id, "unit_to": n.id})
    off_last = offset(last)
    spans[-1]["end"] = min(duration, off_last + (min(PAD_TAIL, room_after(last, off_last)) if last.id + 1 < len(units) else PAD_TAIL))

    merged: list[dict] = []
    for sp in spans:
        sp["start"], sp["end"] = round(max(0.0, sp["start"]), 3), round(min(duration, sp["end"]), 3)
        if merged and sp["start"] <= merged[-1]["end"] + 0.02:
            merged[-1]["end"], merged[-1]["unit_to"] = max(merged[-1]["end"], sp["end"]), sp["unit_to"]
        else:
            merged.append(sp)
    return merged, pauses
