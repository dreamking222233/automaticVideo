#!/usr/bin/env python
"""把每条「成品」的音频对齐回「待剪辑」原片，反推出手动剪辑时每一刀的位置。

原理：成品是原片的若干连续片段拼接而成（实测波形相关度 ~0.99，没有变速），
所以成品里的每个时间点 t 都对应原片的 t + offset，offset 在一个片段内恒定，
每剪一刀 offset 跳变一次。沿着成品往后走，offset 对不上了就全局重新定位，
再把刀口位置细化到采样点。

输出 analysis/out/alignments.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import fftconvolve

SR = 16000
ROOT = Path(__file__).resolve().parent.parent
AUDIO = ROOT / "analysis/cache/audio"
OUT = ROOT / "analysis/out"

W = SR // 2  # 逐窗校验的窗口 0.5s
H = SR // 10  # 步长 0.1s
G = SR  # 全局定位窗口 1.0s
GOOD = 0.80  # 当前 offset 仍然成立的相关度
FOUND = 0.75  # 全局定位可信的相关度
MARGIN = 0.20  # 全局定位最优与次优的差距
SILENT_RMS = 0.0015  # 低于此能量的窗口不用来判断


def load(p: Path) -> np.ndarray:
    x, sr = sf.read(str(p), dtype="float32")
    assert sr == SR, (p, sr)
    return x


class Raw:
    def __init__(self, x: np.ndarray):
        self.x = x
        self.cs = np.concatenate([[0.0], np.cumsum(x.astype(np.float64) ** 2)])


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x.astype(np.float64) ** 2))) if len(x) else 0.0


def global_search(raw: Raw, w: np.ndarray):
    """在整条原片里找窗口 w 的最佳位置 → (起点采样, 相关度, 次优相关度)"""
    n = len(w)
    if n < SR // 5 or len(raw.x) < n:
        return None
    w64 = w.astype(np.float64)
    we = float(np.sqrt(np.dot(w64, w64)))
    if we / np.sqrt(n) < SILENT_RMS:
        return None
    c = fftconvolve(raw.x, w[::-1], mode="valid")
    e = np.sqrt(np.maximum(raw.cs[n:] - raw.cs[:-n], 1e-12))
    nc = c / (e * we)
    nc[e / np.sqrt(n) < SILENT_RMS / 2] = 0.0
    k = int(np.argmax(nc))
    best = float(nc[k])
    lo, hi = max(0, k - SR // 20), min(len(nc), k + SR // 20)
    nc[lo:hi] = -1.0
    return k, best, float(nc.max())


def ncc_at(raw: Raw, fin: np.ndarray, t: int, d: int, n: int):
    """成品 [t, t+n) 与原片 [t+d, t+d+n) 的相关度；越界/静音返回 None"""
    s = t + d
    if s < 0 or s + n > len(raw.x) or t + n > len(fin):
        return None
    a = fin[t : t + n].astype(np.float64)
    b = raw.x[s : s + n].astype(np.float64)
    ea, eb = np.dot(a, a), np.dot(b, b)
    if np.sqrt(ea / n) < SILENT_RMS:
        return None
    den = np.sqrt(ea * eb)
    return float(np.dot(a, b) / den) if den > 1e-12 else 0.0


def reliable(r) -> bool:
    return r is not None and r[1] >= FOUND and r[1] - r[2] >= MARGIN


def refine(raw: Raw, fin: np.ndarray, d1: int, d2: int, lo: int, hi: int) -> int:
    """在成品 [lo, hi) 里找刀口 b：b 之前按 d1 对齐、b 之后按 d2 对齐。

    把区间切成 5ms 小块，分别算与两种 offset 的相关度（与音量无关——个别成品
    做过降噪，安静处被压低，不能比较绝对误差），刀口取
    「之前的块更像 d1、之后的块更像 d2」累计得分最高的位置。
    """
    BLK = SR // 200  # 5ms

    def pick(d: int) -> np.ndarray:
        out = np.zeros(hi - lo, dtype=np.float64)
        s0, s1 = lo + d, hi + d
        a, b = max(s0, 0), min(s1, len(raw.x))
        if b > a:
            out[a - s0 : b - s0] = raw.x[a:b]
        return out

    n = (hi - lo) // BLK
    if n < 2:
        return lo
    a = fin[lo : lo + n * BLK].astype(np.float64).reshape(n, BLK)
    a = a - a.mean(1, keepdims=True)
    ea = (a * a).sum(1)

    def block_ncc(d: int) -> np.ndarray:
        r = pick(d)[: n * BLK].reshape(n, BLK)
        r = r - r.mean(1, keepdims=True)
        den = np.sqrt(ea * (r * r).sum(1))
        return np.where(den > 1e-10, (a * r).sum(1) / np.maximum(den, 1e-10), 0.0)

    score = block_ncc(d1) - block_ncc(d2)
    prefix = np.concatenate([[0.0], np.cumsum(score)])
    return lo + int(np.argmax(prefix)) * BLK


def align(raw_x: np.ndarray, fin: np.ndarray) -> dict:
    raw = Raw(raw_x)
    F = len(fin)
    searches = 0

    # 1) 第一个锚点
    t, first = 0, None
    while t + G <= F:
        r = global_search(raw, fin[t : t + G])
        searches += 1
        if reliable(r):
            first = (t, r[0] - t)
            break
        t += 2 * H
    if first is None:
        return {"ok": False, "reason": "找不到任何可对齐的片段", "segments": []}
    t, cur = first
    segs: list[list[int]] = []  # [fin_start, fin_end, offset]
    seg_start, last_good_end = 0, t + G

    # 2) 向后跟踪
    while t + W <= F:
        v = ncc_at(raw, fin, t, cur, W)
        in_range = 0 <= t + cur and t + cur + W <= len(raw.x)
        if in_range and (v is None or v >= GOOD):
            if v is not None:
                last_good_end = t + W
            t += H
            continue
        # 当前 offset 对不上了：往后找一个新的可信 offset
        tt, found = t, None
        while tt + W <= F:
            v2 = ncc_at(raw, fin, tt, cur, W)
            if v2 is not None and v2 >= GOOD:
                break  # 误报，原 offset 又对上了
            r = global_search(raw, fin[tt : min(tt + G, F)])
            searches += 1
            if reliable(r) and abs((r[0] - tt) - cur) > 2:
                found = (tt, r[0] - tt)
                break
            tt += H
        if found is None:
            if tt + W > F:
                break
            t = tt
            continue
        tn, dn = found
        bcut = refine(raw, fin, cur, dn, max(seg_start, last_good_end - W), min(F, tn + G))
        segs.append([seg_start, bcut, cur])
        seg_start, cur, last_good_end, t = bcut, dn, tn + W, tn
    segs.append([seg_start, F, cur])

    # 3) 质量复核：每 0.2s 一块，按最终 offset 算相关度
    B = SR // 5
    checked = bad = 0
    bad_runs: list[list[float]] = []
    for fs, fe, d in segs:
        for s in range(fs, fe - B + 1, B):
            v = ncc_at(raw, fin, s, d, B)
            if v is None:
                continue
            checked += 1
            if v < 0.6:
                bad += 1
                if bad_runs and abs(bad_runs[-1][1] - s / SR) < 1e-6:
                    bad_runs[-1][1] = (s + B) / SR
                else:
                    bad_runs.append([s / SR, (s + B) / SR])

    # 成品相对原片的音量比例（各窗口的中位数，仅作参考信息）
    gs = []
    for fs, fe, d in segs:
        for s in range(fs, fe - W + 1, W):
            if ncc_at(raw, fin, s, d, W) is None:
                continue
            a = fin[s : s + W].astype(np.float64)
            b = raw.x[s + d : s + d + W].astype(np.float64)
            gs.append(float(np.dot(a, b) / max(np.dot(b, b), 1e-12)))
    gain = float(np.median(gs)) if gs else 1.0
    gain_spread = float(np.percentile(gs, 90) - np.percentile(gs, 10)) if gs else 0.0

    out_segs = [
        {
            "fin_start": round(fs / SR, 4),
            "fin_end": round(fe / SR, 4),
            "raw_start": round((fs + d) / SR, 4),
            "raw_end": round((fe + d) / SR, 4),
        }
        for fs, fe, d in segs
    ]
    return {
        "ok": True,
        "gain": round(gain, 4),
        "gain_spread": round(gain_spread, 4),
        "segments": out_segs,
        "quality": {
            "checked_blocks": checked,
            "bad_blocks": bad,
            "bad_runs_fin": [[round(a, 2), round(b, 2)] for a, b in bad_runs],
            "global_searches": searches,
        },
    }


def cuts_from_segments(segs: list[dict], raw_dur: float) -> list[dict]:
    cuts = []
    if not segs:
        return cuts
    if segs[0]["raw_start"] > 0.02:
        cuts.append({"type": "head", "raw_start": 0.0, "raw_end": segs[0]["raw_start"]})
    for a, b in zip(segs, segs[1:]):
        cuts.append({"type": "internal", "raw_start": a["raw_end"], "raw_end": b["raw_start"]})
    if raw_dur - segs[-1]["raw_end"] > 0.02:
        cuts.append({"type": "tail", "raw_start": segs[-1]["raw_end"], "raw_end": round(raw_dur, 4)})
    for c in cuts:
        c["dur"] = round(c["raw_end"] - c["raw_start"], 4)
    return cuts


def natural_key(s: str):
    import re

    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s)]


def pair_up(date_dir: Path) -> list[tuple[Path, Path, str]]:
    """按文件名配对；名字对不上的（如 11.7 的 IMG_xxxx）按内容匹配"""
    raws = sorted((date_dir / "raw").glob("*.wav"), key=lambda p: natural_key(p.stem))
    fins = sorted((date_dir / "fin").glob("*.wav"), key=lambda p: natural_key(p.stem))
    by_name = {p.stem.lower(): p for p in raws}
    pairs, left_f = [], []
    for f in fins:
        r = by_name.pop(f.stem.lower(), None)
        if r is not None:
            pairs.append((r, f, "name"))
        else:
            left_f.append(f)
    left_r = list(by_name.values())
    if left_f:
        raw_objs = {r: Raw(load(r)) for r in left_r}
        for f in left_f:
            fx = load(f)
            best = None
            for r, ro in raw_objs.items():
                score = 0.0
                for frac in (0.25, 0.5, 0.75):
                    s = int(len(fx) * frac)
                    res = global_search(ro, fx[s : s + G])
                    if res:
                        score += res[1]
                if best is None or score > best[1]:
                    best = (r, score)
            pairs.append((best[0], f, f"content(score={best[1] / 3:.2f})"))
    return pairs


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    only = sys.argv[1:]  # 可选：只跑某些日期
    results = []
    for date_dir in sorted(AUDIO.iterdir(), key=lambda p: natural_key(p.name)):
        if only and date_dir.name not in only:
            continue
        for r, f, how in pair_up(date_dir):
            raw_x, fin_x = load(r), load(f)
            res = align(raw_x, fin_x)
            raw_dur, fin_dur = len(raw_x) / SR, len(fin_x) / SR
            res.update(
                date=date_dir.name,
                raw=r.stem,
                fin=f.stem,
                paired_by=how,
                raw_dur=round(raw_dur, 3),
                fin_dur=round(fin_dur, 3),
                cuts=cuts_from_segments(res["segments"], raw_dur),
            )
            results.append(res)
            q = res.get("quality", {})
            kept = sum(s["raw_end"] - s["raw_start"] for s in res["segments"])
            print(
                f"{date_dir.name:>6}/{f.stem:<6} raw {raw_dur:6.1f}s → fin {fin_dur:6.1f}s  "
                f"片段 {len(res['segments']):2d}  对齐覆盖 {kept:6.1f}s  "
                f"坏块 {q.get('bad_blocks', '-')}/{q.get('checked_blocks', '-')}  "
                f"全局搜索 {q.get('global_searches', '-')}  [{how}]",
                flush=True,
            )
    dst = OUT / ("alignments.json" if not only else f"alignments_{'_'.join(only)}.json")
    dst.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    print("→", dst)


if __name__ == "__main__":
    main()
