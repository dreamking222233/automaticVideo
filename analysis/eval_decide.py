#!/usr/bin/env python
"""用 53 条手动剪辑当标准答案，评测「稿子还原 + 剪辑决策」。

用法: eval_decide.py [版本名]   结果缓存在 analysis/cache/llm/<版本名>/，重跑不重复花钱。
"""
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from common import ROOT, alignments, batch_of, build_units, gt_labels, transcript  # noqa: E402

from app.core import decide as D  # noqa: E402
from app.core import script_infer as S  # noqa: E402

VER = sys.argv[1] if len(sys.argv) > 1 else "v1"
CACHE = ROOT / "analysis/cache/llm" / VER
CACHE.mkdir(parents=True, exist_ok=True)

AL = alignments()
items = [{"al": al, "units": build_units(transcript(al)), "batch": batch_of(al["date"], al["fin"])} for al in AL]
batches = defaultdict(list)
for it in items:
    batches[it["batch"]].append(it)


def cached(path, fn):
    if path.exists():
        return json.loads(path.read_text())
    val = fn()
    path.write_text(json.dumps(val, ensure_ascii=False, indent=1))
    return val


def get_script(b):
    return cached(CACHE / f"script_{b}.json", lambda: dict(zip(("sentences", "usage"), S.infer_script([it["units"] for it in batches[b]]))))


def get_decision(it):
    al = it["al"]
    script = get_script(it["batch"])["sentences"]
    return cached(CACHE / f"dec_{al['date']}_{al['fin']}.json", lambda: dict(zip(("decisions", "usage"), D.decide(it["units"], script))))


with ThreadPoolExecutor(7) as ex:
    list(ex.map(get_script, batches))
with ThreadPoolExecutor(6) as ex:
    decs = list(ex.map(get_decision, items))

tot = wrong = lost = left = 0
perfect = 0
tok_in = tok_out = 0
rows = []
for it, d in zip(items, decs):
    al, units = it["al"], it["units"]
    gt = gt_labels(al, units)
    errs = []
    for u, g, p in zip(units, gt, d["decisions"]):
        if 0.2 < g < 0.8:
            continue  # 真实刀口切在片段中间，不计分
        tot += 1
        if (g >= 0.5) != p["keep"]:
            wrong += 1
            kind = "误剪" if g >= 0.5 else "漏剪"
            lost += kind == "误剪"
            left += kind == "漏剪"
            errs.append((kind, u.id, round(u.start, 1), "学生" if u.is_main else "其他", u.text, p["reason"], p["note"]))
    perfect += not errs
    tok_in += d["usage"].get("prompt_tokens", 0)
    tok_out += d["usage"].get("completion_tokens", 0)
    rows.append((al["date"], al["fin"], len(units), errs))

print(f"版本 {VER}: 片段 {tot} 个，判断错 {wrong} 个（准确率 {1 - wrong / tot:.2%}）；误剪(该留的剪了) {lost}，漏剪(该剪的留了) {left}")
print(f"完全一致的视频: {perfect}/{len(items)}   用量: 输入 {tok_in} 输出 {tok_out} tokens")
for date, fin, n, errs in rows:
    if errs:
        print(f"-- {date}/{fin} ({n} 片段) 错 {len(errs)}")
        for e in errs:
            print("    ", e)
