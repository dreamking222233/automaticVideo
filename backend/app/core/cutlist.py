"""把「保留哪些片段」变成精确的时间区间（剪辑表）。

刀口规则来自对用户 203 处手动刀口的统计：
- 出点：上一个字的声音结束后约 0.24s
- 入点：下一个字的声音开始前约 0.18s
- 成品开头留约 0.32s、结尾留约 0.42s
声音的起止用音频能量来定（比语音识别给的字时间更准）。
同时支持：
1. 自适应底噪与非静音事件检测（保护道具声、吹气声、拍打声不被当成静音切掉）；
2. 按片段停顿容忍上限（动作提示语/标准示范锚点）与手动撤销停顿/片头/片尾修剪。
"""
from __future__ import annotations

import re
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
ACTION_HEAD_PAD = 1.0   # 开场道具/惊堂木前留足抬手动作画面
ACTION_TAIL_PAD = 0.65  # 收尾道具/惊堂木后留足余音与收势动作
EDGE_SNAP_HEAD = 0.85   # 若片头仅需裁掉 <= 0.85s 且前面无被剪废话，直接从 0.0 开始不碎切
EDGE_SNAP_TAIL = 0.60   # 若片尾仅需裁掉 <= 0.60s 且后面无被剪废话，直接保留到片尾不碎切

# 剧情动作提示词：句后大概率紧跟吹气、闻味、敲击或摇晃道具等非语音表演
_ACTION_CUE_RE = re.compile(
    r"(吹.*气|轻轻一吹|吹了吹|吸.*气|闻了闻|嗅了嗅|敲了敲|拍了拍|摇了摇|听一听|打.*喷嚏|挠了挠)"
)


def has_action_cue(text: str) -> bool:
    """判断句中是否包含容易伴随道具声或吹气动作的提示语。"""
    return bool(text and _ACTION_CUE_RE.search(text))


@dataclass
class Energy:
    """整条音频的逐帧响度，以及「近讲人声」与「非静音声响事件」判定"""

    db: np.ndarray
    loud: np.ndarray
    noise_db: float = -70.0
    speech_db: float = -20.0
    event_thr: float = -47.0

    @classmethod
    def from_audio(cls, x: np.ndarray) -> "Energy":
        n = len(x) // FRAME
        if n <= 0:
            db = np.array([-70.0], dtype=np.float64)
            loud = np.array([False], dtype=bool)
            return cls(db, loud, -70.0, -20.0, -47.0)
        e = (x[: n * FRAME].astype(np.float64).reshape(n, FRAME) ** 2).mean(1)
        db = 10 * np.log10(e + 1e-10)
        noise_db = float(np.percentile(db, 15))
        speech_db = float(np.percentile(db, 90))
        loud = db > speech_db - 18
        # 自适应非静音事件阈值：既高于环境底噪 12dB，又能捕捉较轻的吹气与道具声
        event_thr = max(noise_db + 12.0, speech_db - 26.0, -47.0)
        return cls(db, loud, noise_db, speech_db, event_thr)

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

    def detect_events(self, lo: float, hi: float, pad_guard: float = 0.10) -> list[tuple[float, float]]:
        """在 [lo + pad_guard, hi - pad_guard] 内检测非静音有声事件区间 [(start, end), ...]。

        用于识别停顿区间内的道具声、吹气声、拍打声，避免被「收紧停顿」误裁剪。
        """
        a = max(0, int((lo + pad_guard) * SR / FRAME))
        b = min(len(self.db) - 1, int((hi - pad_guard) * SR / FRAME))
        if b < a:
            return []
        active = [i for i in range(a, b + 1) if self.db[i] > self.event_thr]
        if not active:
            return []

        # 将间距 <= 0.22s（11 帧）的活跃帧聚类，避免道具连击或吹气断续被拆散
        clusters: list[tuple[int, int]] = []
        cur_s = cur_e = active[0]
        for idx in active[1:]:
            if idx - cur_e <= 12:
                cur_e = idx
            else:
                clusters.append((cur_s, cur_e))
                cur_s = cur_e = idx
        clusters.append((cur_s, cur_e))

        events: list[tuple[float, float]] = []
        for s_idx, e_idx in clusters:
            if e_idx - s_idx + 1 < 4:  # 至少持续 80ms，过滤瞬时杂音毛刺
                continue
            if float(np.max(self.db[s_idx : e_idx + 1])) < self.event_thr + 1.5:
                continue
            events.append((round(s_idx * FRAME / SR, 3), round((e_idx + 1) * FRAME / SR, 3)))
        return events


TIGHTEN_OVER = 1.5  # 没有批内基准时：停顿超过它就收紧（用户手动剪辑里 >1.5s 的停顿 95% 都收紧了）
MARGIN = 0.5  # 有批内基准时：比同位置的正常停顿多出这么多才收紧
MIN_PAUSE = 0.35  # 收紧后至少留这么长
SPLICE_PAUSE = PAD_OUT + PAD_IN  # 接缝处的默认停顿
OUT_SHARE = PAD_OUT / SPLICE_PAUSE  # 停顿里分给出点一侧的比例
GUARD = 0.06  # 留白离相邻被剪声音至少这么远


def _edge_bounds(
    units: list[Unit],
    kept: list[Unit],
    energy: Energy,
    duration: float,
    *,
    head_lead: float | None = None,
    tail_lead: float | None = None,
) -> tuple[float, float]:
    """计算片头保留起点与片尾保留终点，兼顾开场/收尾惊堂木道具声及标准示范节奏。"""
    first, last = kept[0], kept[-1]
    prev_end = units[first.id - 1].end if first.id > 0 else 0.0
    on0 = energy.onset(first.start, max(prev_end, first.start - SEARCH), first.start + SEARCH / 2)
    search_lo = (prev_end + GUARD) if first.id > 0 else 0.0
    room_bef0 = max(0.0, on0 - prev_end - GUARD)
    default_start = max(search_lo, on0 - (min(PAD_HEAD, room_bef0) if first.id > 0 else PAD_HEAD))

    # 1. 检测开场前的非静音事件（惊堂木拍桌、甩扇、敲击道具等），但不能跨过已剪除的老师/废话边界
    head_events = energy.detect_events(search_lo, on0, pad_guard=0.04)
    if head_events:
        lookback = max(4.5, (head_lead or 0.0) + 1.5)
        valid_head: list[tuple[float, float]] = []
        next_anchor = on0
        for ev_s, ev_e in reversed(head_events):
            if ev_e < on0 - lookback:
                break
            if next_anchor - ev_e > 2.5 and valid_head:
                break
            if not valid_head and next_anchor - ev_e > lookback:
                break
            valid_head.append((ev_s, ev_e))
            next_anchor = ev_s
        if valid_head:
            default_start = min(default_start, max(search_lo, valid_head[-1][0] - ACTION_HEAD_PAD))

    # 2. 若老师标准示范在开场前保留了表演前奏/声响，按示范前奏时长兜底保护片头
    if head_lead is not None and head_lead > PAD_HEAD:
        default_start = min(default_start, max(search_lo, on0 - (head_lead + 0.5)))

    # 3. 无前置废话且片头余量 <= EDGE_SNAP_HEAD 时，直接从 0.0 起播避免开场画面刚起就被切一刀
    if first.id == 0 and default_start <= EDGE_SNAP_HEAD:
        default_start = 0.0

    has_after = last.id + 1 < len(units)
    nxt = units[last.id + 1].start if has_after else duration
    off_last = max(energy.offset(last.end, last.end - SEARCH / 2, min(nxt, last.end + SEARCH)), min(last.end, nxt))
    search_hi = max(off_last, nxt - GUARD) if has_after else duration
    room_aft = max(0.0, nxt - off_last - GUARD)
    default_end = min(search_hi, off_last + (min(PAD_TAIL, room_aft) if has_after else PAD_TAIL))

    # 4. 检测结尾后的非静音事件（收尾惊堂木、收扇、道具余音等）
    tail_events = energy.detect_events(off_last, search_hi, pad_guard=0.04)
    if tail_events:
        lookahead = max(4.0, (tail_lead or 0.0) + 1.5)
        valid_tail: list[tuple[float, float]] = []
        prev_anchor = off_last
        for ev_s, ev_e in tail_events:
            if ev_s > off_last + lookahead:
                break
            if ev_s - prev_anchor > 2.5:
                break
            valid_tail.append((ev_s, ev_e))
            prev_anchor = ev_e
        if valid_tail:
            default_end = max(default_end, min(search_hi, valid_tail[-1][1] + ACTION_TAIL_PAD))

    # 5. 若老师标准示范在结尾后保留了收势余韵，按示范余韵时长兜底保护片尾
    if tail_lead is not None and tail_lead > PAD_TAIL:
        default_end = max(default_end, min(search_hi, off_last + tail_lead + 0.4))

    # 6. 无后置废话且距离片尾 <= EDGE_SNAP_TAIL 时，直接保留到视频末尾
    if not has_after and (duration - default_end) <= EDGE_SNAP_TAIL:
        default_end = duration

    return max(0.0, default_start), min(duration, default_end)


def plan_cuts(
    units: list[Unit],
    keep: list[bool],
    energy: Energy,
    duration: float,
    *,
    pause_norms: dict[int, float] | None = None,
    pause_margins: dict[int, float] | None = None,
    keep_pauses: set[tuple[int, int]] | None = None,
    keep_head: bool = False,
    keep_tail: bool = False,
    head_lead: float | None = None,
    tail_lead: float | None = None,
    tighten: bool = True,
    margin: float = MARGIN,
) -> tuple[list[dict], list[dict]]:
    """→ (保留的时间区间, 停顿处理记录)

    保留区间: [{start, end, unit_from, unit_to}]（原片时间，秒）
    停顿处理: [{kind: "收紧停顿"|"接缝", unit_before, unit_after, before, after, norm, ...}]
    pause_norms: 片段编号 → 该片段之后的批内/示范正常停顿（rhythm.unit_targets 的结果）
    pause_margins: 片段编号 → 该片段停顿的额外容忍度（来自示范音效锚点）
    keep_pauses: 用户手动撤销了「收紧停顿」的边界集合 {(unit_before, unit_after)}
    keep_head / keep_tail: 是否保留完整片头 / 片尾（撤销首尾修剪）
    head_lead / tail_lead: 示范音视频在首字前 / 末字后保留的前奏或余韵时长（秒）
    """
    kept = [u for u in units if keep[u.id]]
    if not kept:
        return [], []
    pause_norms = pause_norms or {}
    pause_margins = pause_margins or {}
    keep_pauses = keep_pauses or set()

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

    default_start, default_end = _edge_bounds(
        units, kept, energy, duration, head_lead=head_lead, tail_lead=tail_lead,
    )
    first = kept[0]
    start = 0.0 if keep_head else default_start
    spans = [{"start": start, "end": 0.0, "unit_from": first.id, "unit_to": first.id}]
    pauses: list[dict] = []
    for p, n in zip(kept, kept[1:]):
        off_p, on_n = offset(p), onset(n)
        norm = pause_norms.get(p.id)
        if n.id == p.id + 1:  # 相邻的两个保留片段：自然停顿
            silence = on_n - off_p
            cur_margin = pause_margins.get(p.id, margin)
            limit = norm + cur_margin if norm is not None else TIGHTEN_OVER
            if has_action_cue(p.text):
                limit = max(limit, 2.6)
            target = max(norm, MIN_PAUSE) if norm is not None else SPLICE_PAUSE
            if not tighten or silence <= limit or silence <= target + 0.1:
                spans[-1]["unit_to"] = n.id
                continue

            out_pad, in_pad = target * OUT_SHARE, target * (1 - OUT_SHARE)
            events = energy.detect_events(off_p, on_n)
            cut_s = off_p + out_pad
            cut_e = on_n - in_pad
            after_dur = target
            if events:
                ev_start, ev_end = events[0][0], events[-1][1]
                pre_sil = ev_start - off_p
                post_sil = on_n - ev_end
                # 若声响事件前后都没超过停顿阈值，说明整段停顿都是道具或表演声音，直接保留
                if pre_sil <= limit and post_sil <= limit:
                    spans[-1]["unit_to"] = n.id
                    continue
                if post_sil >= pre_sil and post_sil > max(limit, target + 0.1):
                    # 道具/吹气声靠前，仅裁剪事件后面的纯静音段
                    cut_s = ev_end + out_pad
                    cut_e = on_n - in_pad
                    after_dur = silence - max(0.0, cut_e - cut_s)
                elif pre_sil > post_sil and pre_sil > max(limit, target + 0.1):
                    # 道具/吹气声靠后，仅裁剪事件前面的纯静音段
                    cut_s = off_p + out_pad
                    cut_e = ev_start - in_pad
                    after_dur = silence - max(0.0, cut_e - cut_s)
                else:
                    spans[-1]["unit_to"] = n.id
                    continue
                if cut_e - cut_s < 0.15:
                    spans[-1]["unit_to"] = n.id
                    continue

            if (p.id, n.id) in keep_pauses:
                pauses.append({
                    "kind": "收紧停顿",
                    "unit_before": p.id,
                    "unit_after": n.id,
                    "before": round(silence, 2),
                    "after": round(silence, 2),
                    "norm": norm,
                    "reverted": True,
                    "cut_start": round(cut_s, 3),
                    "cut_end": round(cut_e, 3),
                    "has_sound_nearby": bool(events),
                })
                spans[-1]["unit_to"] = n.id
                continue

            pauses.append({
                "kind": "收紧停顿",
                "unit_before": p.id,
                "unit_after": n.id,
                "before": round(silence, 2),
                "after": round(max(0.0, after_dur), 2),
                "norm": norm,
                "has_sound_nearby": bool(events),
            })
            spans[-1]["end"] = cut_s
            spans.append({"start": cut_e, "end": 0.0, "unit_from": n.id, "unit_to": n.id})
            continue

        # 中间有被剪掉的内容：接缝
        # 接缝处也按全班/示范在这个位置的自然停顿来留，但不短于用户一贯的 0.42s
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
    spans[-1]["end"] = duration if keep_tail else default_end

    merged: list[dict] = []
    for sp in spans:
        sp["start"], sp["end"] = round(max(0.0, sp["start"]), 3), round(min(duration, sp["end"]), 3)
        if merged and sp["start"] <= merged[-1]["end"] + 0.02:
            merged[-1]["end"], merged[-1]["unit_to"] = max(merged[-1]["end"], sp["end"]), sp["unit_to"]
        else:
            merged.append(sp)
    return merged, pauses


def default_edge_trims(
    units: list[Unit],
    keep: list[bool],
    energy: Energy,
    duration: float,
    *,
    head_lead: float | None = None,
    tail_lead: float | None = None,
) -> tuple[float, float]:
    """计算首尾默认的空白修剪秒数 (head_trim, tail_trim)，供刀口列表展示与片头/片尾撤销使用。"""
    kept = [u for u in units if keep[u.id]]
    if not kept:
        return 0.0, 0.0
    default_start, default_end = _edge_bounds(
        units, kept, energy, duration, head_lead=head_lead, tail_lead=tail_lead,
    )
    return round(max(0.0, default_start), 3), round(max(0.0, duration - default_end), 3)
