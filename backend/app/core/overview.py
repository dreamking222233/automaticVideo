"""整批总览：稿子的每一句，每个学生读得怎么样（一遍过 / 重读了几次 / 有没有老师提示 / 漏读）。"""
from __future__ import annotations

from . import script_align
from .units import Unit


def sentence_ranges(sentences: list[str]) -> list[tuple[int, int]]:
    """每句在「去标点后的整篇稿子」里的字符区间 [start, end)"""
    out, pos = [], 0
    for s in sentences:
        n = len(script_align.clean(s))
        out.append((pos, pos + n))
        pos += n
    return out


def video_overview(units: list[Unit], keep: list[bool], sentences: list[str]) -> list[dict]:
    ranges = sentence_ranges(sentences)
    script = script_align.clean("".join(sentences))

    def sentence_of(pos: int) -> int:
        return next((i for i, (a, b) in enumerate(ranges) if a <= pos < b), len(ranges) - 1)

    # 保留下来的字对到稿子上 → 每个保留片段属于哪一句
    chars = [(u.id, ch) for u in units if keep[u.id] for _, _, tx in u.chars for ch in script_align.clean(tx)]
    idx = script_align.align("".join(c[1] for c in chars), script)
    unit_sentence: dict[int, int] = {}
    covered = [0] * len(ranges)
    for (uid, _), pos in zip(chars, idx):
        if pos is None:
            continue
        s = sentence_of(pos)
        unit_sentence.setdefault(uid, s)
        covered[s] += 1

    rows = [{"redo": 0, "teacher": False, "kept": "", "dropped": []} for _ in ranges]
    pending: list[Unit] = []  # 还没归属到某一句的被剪片段
    last = 0

    def attribute(s: int) -> None:
        prev_main = False
        for u in pending:
            if u.is_main:
                if not prev_main:
                    rows[s]["redo"] += 1  # 连续的几个被剪学生片段算一次
                rows[s]["dropped"].append(u.text)
            else:
                rows[s]["teacher"] = True
            prev_main = u.is_main
        pending.clear()

    for u in units:
        if not keep[u.id]:
            pending.append(u)
            continue
        s = unit_sentence.get(u.id, last)
        attribute(s)
        rows[s]["kept"] += u.text
        last = s
    attribute(last)  # 结尾处被剪掉的内容算在最后一句上

    for i, (a, b) in enumerate(ranges):
        r = rows[i]
        ratio = covered[i] / max(1, b - a)
        r["status"] = "漏读" if ratio < 0.5 else ("重读" if r["redo"] or r["teacher"] else "一遍过")
    return rows
