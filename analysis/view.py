#!/usr/bin/env python
"""把转写文字和真实剪辑记录叠在一起显示：每段文字标出 保留/剪掉、时间、说话人。

用法: view.py <日期> <成品编号>
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from app.providers import volc_asr  # noqa: E402


def load(date: str, fin: str):
    al = next(r for r in json.load(open(ROOT / "analysis/out/alignments.json")) if r["date"] == date and r["fin"] == fin)
    asr = volc_asr.normalize(json.load(open(ROOT / f"analysis/cache/asr/{date}/raw/{al['raw']}.json")))
    return al, asr


def labelled_runs(al: dict, asr: dict):
    """→ [(kept: bool, speaker, start, end, text)]，按 保留/剪掉 与说话人 的变化分段"""
    segs = al["segments"]

    def kept(t: float) -> bool:
        return any(s["raw_start"] <= t < s["raw_end"] for s in segs)

    runs = []
    for u in asr["utterances"]:
        # 把标点挂回字上：按 utterance.text 顺序扫描
        text, wi, words = u["text"], 0, u["words"]
        pieces = []  # (start, end, text_with_punc)
        for ch in text:
            if wi < len(words) and words[wi]["text"] == ch:
                pieces.append([words[wi]["start"], words[wi]["end"], ch])
                wi += 1
            elif pieces:
                pieces[-1][2] += ch
        if not pieces:  # 字和文本对不上时退化为整句
            pieces = [[u["start"], u["end"], text]]
        for st, en, tx in pieces:
            k = kept((st + en) / 2)
            if runs and runs[-1][0] == k and runs[-1][1] == u["speaker"] and st - runs[-1][3] < 1.5:
                runs[-1][3] = en
                runs[-1][4] += tx
            else:
                runs.append([k, u["speaker"], st, en, tx])
    return runs


if __name__ == "__main__":
    al, asr = load(sys.argv[1], sys.argv[2])
    print(f"{al['date']}/{al['fin']}  原片 {al['raw_dur']:.1f}s → 成品 {al['fin_dur']:.1f}s  保留 {len(al['segments'])} 段")
    for k, spk, st, en, tx in labelled_runs(al, asr):
        print(f"  {'保留' if k else '✂剪掉'} {st:6.1f}-{en:6.1f} 说话人{spk} | {tx}")
