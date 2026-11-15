"""分析脚本共用：读取对齐结果、转写、片段，以及按真实剪辑给片段打标签。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from app.core.units import Unit, build_units  # noqa: E402
from app.providers import volc_asr  # noqa: E402

# 评测用的批次：同一批 = 同一篇稿（9.19 是两个班两篇稿）
def batch_of(date: str, fin: str) -> str:
    if date == "9.19":
        return "9.19a" if int(fin) <= 9 else "9.19b"
    return date


def alignments() -> list[dict]:
    return json.load(open(ROOT / "analysis/out/alignments.json"))


def transcript(al: dict) -> dict:
    return volc_asr.normalize(json.load(open(ROOT / f"analysis/cache/asr/{al['date']}/raw/{al['raw']}.json")))


def kept_overlap(al: dict, start: float, end: float) -> float:
    """[start,end] 这段时间里有多大比例落在真实保留的片段内"""
    if end <= start:
        return 0.0
    ov = sum(max(0.0, min(end, s["raw_end"]) - max(start, s["raw_start"])) for s in al["segments"])
    return ov / (end - start)


def gt_labels(al: dict, units: list[Unit]) -> list[float]:
    return [kept_overlap(al, u.start, u.end) for u in units]
