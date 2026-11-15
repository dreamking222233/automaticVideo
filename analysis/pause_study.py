#!/usr/bin/env python
"""研究「停顿」：每个稿子位置在同一批学生里的正常停顿是多少，用户收紧了哪些停顿。"""
import json
import sys
from collections import defaultdict

import numpy as np

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from common import ROOT, alignments, batch_of, kept_overlap, transcript  # noqa: E402

from app.core import script_align as SA  # noqa: E402
from app.core.units import _chars, main_speaker  # noqa: E402


def script_of(b, cache={}):
    if b not in cache:
        cache[b] = SA.clean("".join(json.load(open(ROOT / f"analysis/cache/llm/v1/script_{b}.json"))["sentences"]))
    return cache[b]


def collect():
    gaps = []
    for al in alignments():
        b = batch_of(al["date"], al["fin"])
        tr = transcript(al)
        ms = main_speaker(tr)
        allwords = [(st, en) for u in tr["utterances"] for st, en, tx in _chars(u)]
        chars = []
        for u in tr["utterances"]:
            if u["speaker"] != ms:
                continue
            for st, en, tx in _chars(u):
                c = SA.clean(tx)
                if c and kept_overlap(al, st, en) >= 0.5:
                    chars += [(st, en, ch) for ch in c]
        idx = SA.align("".join(c[2] for c in chars), script_of(b))
        cuts = [c for c in al["cuts"] if c["type"] == "internal"]
        for k in range(len(chars) - 1):
            if idx[k] is None or idx[k + 1] != idx[k] + 1:
                continue
            lo, hi = chars[k][1], chars[k + 1][0]
            if hi - lo < 0.02:
                gaps.append(dict(batch=b, vid=f"{al['date']}/{al['fin']}", pos=idx[k], gap=0.0, removed=0.0, kind="none"))
                continue
            removed = sum(max(0, min(c["raw_end"], hi) - max(c["raw_start"], lo)) for c in cuts)
            speech_inside = any(lo + 0.02 < (s + e) / 2 < hi - 0.02 for s, e in allwords)
            kind = "none" if removed < 0.15 else ("splice" if speech_inside else "pause")
            gaps.append(dict(batch=b, vid=f"{al['date']}/{al['fin']}", pos=idx[k], gap=hi - lo, removed=removed, kind=kind))
    return gaps


if __name__ == "__main__":
    gaps = collect()
    print(f"字间空隙 {len(gaps)}: 没动 {sum(g['kind'] == 'none' for g in gaps)}, 纯收紧停顿 {sum(g['kind'] == 'pause' for g in gaps)}, 重读接缝 {sum(g['kind'] == 'splice' for g in gaps)}")
    # 批内基准：同一位置，各学生"自然读出"的停顿（接缝处的不算）的中位数
    bypos = defaultdict(list)
    for g in gaps:
        if g["kind"] != "splice":
            bypos[(g["batch"], g["pos"])].append(g["gap"])
    norm = {k: float(np.median(v)) for k, v in bypos.items() if len(v) >= 3}
    cand = [g for g in gaps if g["kind"] != "splice" and g["gap"] >= 0.5 and (g["batch"], g["pos"]) in norm]
    y = np.array([g["kind"] == "pause" for g in cand])
    gap = np.array([g["gap"] for g in cand])
    nm = np.array([norm[(g["batch"], g["pos"])] for g in cand])
    print(f"≥0.5s 的自然停顿（该位置有批内基准）: {len(cand)} 个，其中你收紧了 {y.sum()} 个")

    def rep(name, pred):
        tp = (pred & y).sum()
        print(f"  {name:36s} 会收紧 {pred.sum():3d}  与你一致 {tp:3d}  准确 {tp / max(pred.sum(), 1):.0%}  覆盖 {tp / max(y.sum(), 1):.0%}")

    for T in (0.8, 1.0, 1.2, 1.5):
        rep(f"固定阈值：停顿 > {T}s", gap > T)
    for d in (0.3, 0.4, 0.5, 0.6, 0.8):
        rep(f"批内相对：比该位置正常停顿多 > {d}s", gap - nm > d)
    for k, d in ((1.5, 0.4), (2.0, 0.4), (2.0, 0.5)):
        rep(f"批内相对：> {k} 倍 且 多 > {d}s", (gap > k * nm) & (gap - nm > d))
    after = np.array([g["gap"] - g["removed"] for g in cand if g["kind"] == "pause"])
    print(f"你收紧后的停顿：中位 {np.median(after):.2f}s；这些位置的批内正常停顿：中位 {np.median(nm[y]):.2f}s；相关系数 {np.corrcoef(after, nm[y])[0, 1]:.2f}")
    v = np.array(list(norm.values()))
    print(f"各稿子位置的正常停顿：≥0.3s 的位置 {int((v >= 0.3).sum())} 个，≥0.6s 的 {int((v >= 0.6).sum())} 个，最大 {v.max():.2f}s")
    # 你没动、但明显长于基准的停顿
    odd = [(g["vid"], g["pos"], round(g["gap"], 2), round(norm[(g['batch'], g['pos'])], 2)) for g in cand if g["kind"] == "none" and g["gap"] - norm[(g["batch"], g["pos"])] > 0.8]
    print(f"你没动、但比基准多 0.8s 以上的停顿 {len(odd)} 个:", odd[:12])
