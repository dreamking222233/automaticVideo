"""整批节奏分析：稿子每个位置的「正常停顿」由同一批学生共同决定。

某个学生在某处停得明显比大家久（忘词、等老师提示），就收紧到大家的正常水平；
段落之间本来就该停得久的地方，因为大家都停得久，基准自然就长，不会被误剪。
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from . import script_align
from .units import Unit

MIN_SAMPLES = 3  # 一个位置至少要有这么多学生的数据，才算有批内基准


@dataclass
class Gap:
    pos: int  # 稿子位置：第 pos 个字之后
    gap: float  # 这个学生在这里的停顿（秒）
    unit_before: int  # 停顿前、后的片段编号
    unit_after: int
    natural: bool  # True=学生自然读出的停顿；False=重读接缝（中间有被剪掉的内容）


def video_gaps(units: list[Unit], keep: list[bool], script_clean: str) -> list[Gap]:
    """一条视频里，保留下来的相邻两个字之间的停顿，以及它们在稿子里的位置"""
    chars = []  # (片段编号, start, end, 字)
    for u in units:
        if keep[u.id]:
            for st, en, tx in u.chars:
                chars += [(u.id, st, en, ch) for ch in script_align.clean(tx)]
    idx = script_align.align("".join(c[3] for c in chars), script_clean)
    out = []
    for k in range(len(chars) - 1):
        if idx[k] is None or idx[k + 1] != idx[k] + 1:
            continue  # 只看在稿子里也紧挨着的两个字
        ua, ub = chars[k][0], chars[k + 1][0]
        out.append(Gap(idx[k], max(0.0, chars[k + 1][1] - chars[k][2]), ua, ub, ub - ua <= 1))
    return out


def batch_norms(all_gaps: list[list[Gap]]) -> dict[int, float]:
    """稿子位置 → 这一批学生在该处的正常停顿（中位数）"""
    by_pos: dict[int, list[float]] = {}
    for gaps in all_gaps:
        for g in gaps:
            if g.natural:
                by_pos.setdefault(g.pos, []).append(g.gap)
    return {pos: median(v) for pos, v in by_pos.items() if len(v) >= MIN_SAMPLES}


def unit_targets(
    gaps: list[Gap],
    norms: dict[int, float],
    pos_margins: dict[int, float] | None = None,
) -> tuple[dict[int, float], dict[int, float]]:
    """片段编号 → (该片段之后的正常停顿, 该片段停顿容忍度)"""
    targets: dict[int, float] = {}
    margins: dict[int, float] = {}
    pos_margins = pos_margins or {}
    for g in gaps:
        if g.unit_before == g.unit_after:
            continue
        pos = g.pos
        if pos not in norms:
            # 容忍学生个别单字口误造成的 1 字边界偏移：若邻域存在 >= 0.8s 的显著句间停顿基准则沿用
            cand = max(
                ((p, norms[p]) for p in (pos - 1, pos + 1) if p in norms and norms[p] >= 0.8),
                key=lambda x: x[1],
                default=None,
            )
            if cand is None:
                continue
            pos = cand[0]
        targets[g.unit_before] = norms[pos]
        if pos in pos_margins:
            margins[g.unit_before] = pos_margins[pos]
    return targets, margins
