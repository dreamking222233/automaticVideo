#!/usr/bin/env python
"""基于 alignments.json + 能量检测，统计手动剪辑的声学习惯（不依赖语音识别）。"""
import json
from pathlib import Path
import numpy as np, soundfile as sf

SR = 16000; FR = 320  # 20ms 帧
ROOT = Path(__file__).resolve().parent.parent
R = json.load(open(ROOT / "analysis/out/alignments.json"))

def frames_db(x):
    n = len(x) // FR
    e = (x[: n * FR].astype(np.float64).reshape(n, FR) ** 2).mean(1)
    return 10 * np.log10(e + 1e-10)

def runs(mask):
    """布尔数组 → [(start, end)) 的 True 段"""
    d = np.diff(np.concatenate([[0], mask.astype(int), [0]]))
    return list(zip(np.where(d == 1)[0], np.where(d == -1)[0]))

rows = []; gains = []; lead = []; trail = []; nat_pauses = []; splice_pauses = []
for r in R:
    raw, _ = sf.read(str(ROOT / f"analysis/cache/audio/{r['date']}/raw/{r['raw']}.wav"), dtype="float32")
    fin, _ = sf.read(str(ROOT / f"analysis/cache/audio/{r['date']}/fin/{r['fin']}.wav"), dtype="float32")
    db = frames_db(raw)
    ref = np.percentile(db, 90)  # 学生说话的典型响度
    floor = np.percentile(db, 5)
    loud = db > ref - 18  # 近讲（学生）语音
    # 平滑：填补 <160ms 的小洞
    for a, b in runs(~loud):
        if b - a < 8: loud[a:b] = True
    for a, b in runs(loud):
        if b - a < 4: loud[a:b] = False  # 丢掉 <80ms 的毛刺
    speech = runs(loud)
    t = lambda f: f * FR / SR
    def last_speech_end_before(x):
        c = [t(b) for a, b in speech if t(b) <= x + 0.02]
        return max(c) if c else None
    def first_speech_start_after(x):
        c = [t(a) for a, b in speech if t(a) >= x - 0.02]
        return min(c) if c else None
    def inside_speech(x):
        return any(t(a) + 0.03 < x < t(b) - 0.03 for a, b in speech)
    segs = r["segments"]
    # 成品开头/结尾留白
    s0 = first_speech_start_after(segs[0]["raw_start"]); e1 = last_speech_end_before(segs[-1]["raw_end"])
    if s0 is not None: lead.append(s0 - segs[0]["raw_start"])
    if e1 is not None: trail.append(segs[-1]["raw_end"] - e1)
    # 保留片段内部的自然停顿（≥0.25s）
    for s in segs:
        for (a, b), (c, d) in zip(speech, speech[1:]):
            if t(b) >= s["raw_start"] and t(c) <= s["raw_end"] and t(c) - t(b) >= 0.25:
                nat_pauses.append(t(c) - t(b))
    for a, b in zip(segs, segs[1:]):
        out_pt, in_pt = a["raw_end"], b["raw_start"]
        cut = loud[int(out_pt * SR / FR): int(in_pt * SR / FR)]
        cut_db = db[int(out_pt * SR / FR): int(in_pt * SR / FR)]
        le = last_speech_end_before(out_pt); fs = first_speech_start_after(in_pt)
        gb = None if le is None else out_pt - le
        ga = None if fs is None else fs - in_pt
        rows.append(dict(date=r["date"], name=r["fin"], out=out_pt, inp=in_pt, dur=in_pt - out_pt,
                         loud_sec=float(cut.sum() * FR / SR), quiet_only=bool(cut.sum() * FR / SR < 0.12),
                         mid_sec=float(((cut_db > floor + 12) & ~cut).sum() * FR / SR),
                         out_in_speech=inside_speech(out_pt), in_in_speech=inside_speech(in_pt), gb=gb, ga=ga))
        if gb is not None and ga is not None and not inside_speech(out_pt) and not inside_speech(in_pt):
            splice_pauses.append(gb + ga)
    gains.append((r["date"], r["fin"], r["gain"], round(float(ref), 1)))

q = lambda a, ps=(10, 25, 50, 75, 90): " ".join(f"p{p}={np.percentile(a, p):.2f}" for p in ps)
n = len(rows)
print(f"内部刀数 {n}")
print(f"  被剪掉的内容里几乎没有响亮语音(<0.12s) 的刀: {sum(x['quiet_only'] for x in rows)}  ({sum(x['quiet_only'] for x in rows)/n:.0%})")
for lo, hi in [(0, 1), (1, 3), (3, 8), (8, 100)]:
    sub = [x for x in rows if lo <= x["dur"] < hi]
    if sub: print(f"  时长 {lo}-{hi}s: {len(sub):3d} 刀, 其中无响亮语音 {sum(x['quiet_only'] for x in sub):3d}, 被剪响亮语音中位 {np.median([x['loud_sec'] for x in sub]):.2f}s, 较轻声音中位 {np.median([x['mid_sec'] for x in sub]):.2f}s")
print(f"  出点落在语音中间: {sum(x['out_in_speech'] for x in rows)}  入点落在语音中间: {sum(x['in_in_speech'] for x in rows)}")
gb = np.array([x["gb"] for x in rows if x["gb"] is not None and not x["out_in_speech"]])
ga = np.array([x["ga"] for x in rows if x["ga"] is not None and not x["in_in_speech"]])
print("刀口留白  出点前(最后一个字结束→下刀):", q(gb), f"n={len(gb)}")
print("刀口留白  入点后(下刀→下一个字开始):  ", q(ga), f"n={len(ga)}")
print("接合处总停顿:", q(np.array(splice_pauses)), f"n={len(splice_pauses)}")
print("保留片段内自然停顿(≥0.25s):", q(np.array(nat_pauses)), f"n={len(nat_pauses)}")
print("成品开头留白(起点→第一个字):", q(np.array(lead)), f"max={max(lead):.2f}")
print("成品结尾留白(最后一个字→终点):", q(np.array(trail)), f"max={max(trail):.2f}")
print("音量 gain 按日期:")
for d in sorted({g[0] for g in gains}, key=lambda s: [int(p) for p in s.split('.')]):
    gs = [g[2] for g in gains if g[0] == d]
    print(f"  {d:>6}: " + " ".join(f"{g:.2f}" for g in gs))
json.dump(rows, open(ROOT / "analysis/out/cut_stats.json", "w"), ensure_ascii=False, indent=1)
