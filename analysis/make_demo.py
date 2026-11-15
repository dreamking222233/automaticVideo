#!/usr/bin/env python
"""用某一版 AI 决策 + 批内节奏规则，把历史原片实际剪出成片，放到 storage/demo/ 供人工检查。

用法: make_demo.py <版本名> <日期>/<编号> [<日期>/<编号> ...]
"""
import glob
import json
import os
import sys
import time

import soundfile as sf

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from common import ROOT, alignments, batch_of, build_units, transcript  # noqa: E402

from app.core import render, rhythm, script_align  # noqa: E402
from app.core.cutlist import Energy, plan_cuts  # noqa: E402

ver, wanted = sys.argv[1], set(sys.argv[2:])
AL = alignments()
batches = {batch_of(a["date"], a["fin"]) for a in AL if f"{a['date']}/{a['fin']}" in wanted}
for b in batches:
    script = script_align.clean("".join(json.load(open(ROOT / f"analysis/cache/llm/v1/script_{b}.json"))["sentences"]))
    items = []
    for al in AL:
        if batch_of(al["date"], al["fin"]) != b:
            continue
        units = build_units(transcript(al))
        dec = json.loads((ROOT / f"analysis/cache/llm/{ver}/dec_{al['date']}_{al['fin']}.json").read_text())
        keep = [x["keep"] for x in dec["decisions"]]
        items.append((al, units, keep, rhythm.video_gaps(units, keep, script)))
    norms = rhythm.batch_norms([it[3] for it in items])
    for al, units, keep, gaps in items:
        name = f"{al['date']}/{al['fin']}"
        if name not in wanted:
            continue
        x, _ = sf.read(str(ROOT / f"analysis/cache/audio/{al['date']}/raw/{al['raw']}.wav"), dtype="float32")
        cl, pauses = plan_cuts(units, keep, Energy.from_audio(x), al["raw_dur"], pause_norms=rhythm.unit_targets(gaps, norms))
        src = next(f for f in glob.glob(str(ROOT / f"数据/{al['date']}/待剪辑/*")) if os.path.splitext(os.path.basename(f))[0].lower() == al["raw"].lower())
        out = ROOT / f"storage/demo/{al['date']}_{al['fin']}号_AI自动剪.mp4"
        t = time.time()
        res = render.render(src, cl, out)
        n_tight = sum(p["kind"] == "收紧停顿" for p in pauses)
        print(f"{name}: 原片 {al['raw_dur']:.1f}s → AI 成片 {res['duration']:.1f}s（你的成品 {al['fin_dur']:.1f}s）；保留 {len(cl)} 段，其中收紧停顿 {n_tight} 处；导出 {time.time() - t:.0f}s", flush=True)
