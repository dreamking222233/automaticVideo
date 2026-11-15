#!/usr/bin/env python
"""把所有原片（待剪辑）的音频送火山转写，原始结果缓存到 analysis/cache/asr/。已有缓存的跳过。"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from app.providers import volc_asr  # noqa: E402

AUDIO = ROOT / "analysis/cache/audio"
ASR = ROOT / "analysis/cache/asr"
kind = sys.argv[1] if len(sys.argv) > 1 else "raw"  # raw=待剪辑, fin=成品


def job(wav: Path) -> str:
    out = ASR / wav.parent.parent.name / kind / (wav.stem + ".json")
    if out.exists():
        return f"cached {out.relative_to(ASR)}"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        raw = volc_asr.transcribe_raw(wav)
    except volc_asr.AsrError as e:
        return f"FAIL   {wav.relative_to(AUDIO)}: {e}"
    out.write_text(json.dumps(raw, ensure_ascii=False))
    n = volc_asr.normalize(raw)
    return f"ok     {out.relative_to(ASR)}  {n['duration']:.0f}s  {len(n['text'])}字  说话人{sorted({u['speaker'] for u in n['utterances']})}"


wavs = sorted(AUDIO.glob(f"*/{kind}/*.wav"))
with ThreadPoolExecutor(4) as ex:
    for msg in ex.map(job, wavs):
        print(msg, flush=True)
