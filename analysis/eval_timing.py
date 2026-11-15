#!/usr/bin/env python
"""评测刀口位置和成片时长：把「保留哪些片段」换算成时间后，和真实剪辑差多少。

用法: eval_timing.py oracle|<版本名> [norm|fixed|off]
      oracle = 用真实的保留/剪掉标签（只考察刀口换算本身）；<版本名> = 用某一版 AI 决策
      norm = 用批内节奏基准（默认）；fixed = 只用固定 1.5s 规则；off = 不收紧停顿
"""
import json
import sys
from collections import defaultdict

import numpy as np
import soundfile as sf

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from common import ROOT, alignments, batch_of, build_units, gt_labels, transcript  # noqa: E402

from app.core import rhythm, script_align  # noqa: E402
from app.core.cutlist import Energy, plan_cuts  # noqa: E402

mode = sys.argv[1] if len(sys.argv) > 1 else "oracle"
pause_mode = sys.argv[2] if len(sys.argv) > 2 else "norm"

items = []
for al in alignments():
    units = build_units(transcript(al))
    if mode == "oracle":
        keep = [g >= 0.5 for g in gt_labels(al, units)]
    else:
        d = json.loads((ROOT / f"analysis/cache/llm/{mode}/dec_{al['date']}_{al['fin']}.json").read_text())
        keep = [x["keep"] for x in d["decisions"]]
    b = batch_of(al["date"], al["fin"])
    script = script_align.clean("".join(json.load(open(ROOT / f"analysis/cache/llm/v1/script_{b}.json"))["sentences"]))
    items.append({"al": al, "units": units, "keep": keep, "batch": b, "gaps": rhythm.video_gaps(units, keep, script)})
by_batch = defaultdict(list)
for it in items:
    by_batch[it["batch"]].append(it["gaps"])
norms = {b: rhythm.batch_norms(g) for b, g in by_batch.items()}

in_err, out_err, dur_err, n_tight, n_agree = [], [], [], 0, 0
for it in items:
    al = it["al"]
    x, _ = sf.read(str(ROOT / f"analysis/cache/audio/{al['date']}/raw/{al['raw']}.wav"), dtype="float32")
    targets = rhythm.unit_targets(it["gaps"], norms[it["batch"]]) if pause_mode == "norm" else None
    cl, pauses = plan_cuts(it["units"], it["keep"], Energy.from_audio(x), al["raw_dur"], pause_norms=targets, tighten=pause_mode != "off")
    for p in pauses:
        if p["kind"] != "收紧停顿":
            continue
        n_tight += 1
        a, b = it["units"][p["unit_before"]].end, it["units"][p["unit_after"]].start
        removed = sum(max(0, min(c["raw_end"], b) - max(c["raw_start"], a)) for c in al["cuts"] if c["type"] == "internal")
        n_agree += removed > 0.15
    gs, ge = [s["raw_start"] for s in al["segments"]], [s["raw_end"] for s in al["segments"]]
    for c in cl:
        in_err.append(c["start"] - min(gs, key=lambda v: abs(v - c["start"])))
        out_err.append(c["end"] - min(ge, key=lambda v: abs(v - c["end"])))
    dur_err.append(sum(c["end"] - c["start"] for c in cl) - al["fin_dur"])

q = lambda a: " ".join(f"p{p}={np.percentile(a, p):+.2f}" for p in (5, 25, 50, 75, 95))
print(f"[{mode} / 停顿规则 {pause_mode}] 收紧停顿 {n_tight} 处，其中 {n_agree} 处你也收紧了（你一共手动收紧约 61 处）")
for name, e in (("入点", np.array(in_err)), ("出点", np.array(out_err))):
    print(f"  {name}: n={len(e)} 误差 {q(e)}  ≤0.1s {(abs(e) <= 0.1).mean():.0%}  ≤0.2s {(abs(e) <= 0.2).mean():.0%}  >0.5s {(abs(e) > 0.5).sum()} 处")
d = np.array(dur_err)
print(f"  成片时长 - 你的成品时长: 中位 {np.median(d):+.2f}s  |差|≤1s {int((abs(d) <= 1).sum())}/53  ≤2s {int((abs(d) <= 2).sum())}/53  范围 {d.min():+.1f} ~ {d.max():+.1f}s  平均绝对差 {abs(d).mean():.2f}s")
