"""把转写结果切成「片段」(unit)：剪辑决策的最小单位。

切分点：说话人变化、标点、字与字之间的停顿。这样每个片段都是一小句/半句，
片段之间天然有停顿，刀口落在片段边界上就不会切到字。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field

PUNCT = "，。！？、；：,.!?;:"
PAUSE_SPLIT = 0.30  # 字间停顿超过它就切开


@dataclass
class Unit:
    id: int
    start: float
    end: float
    text: str  # 带标点
    speaker: str  # 接口返回的说话人编号
    is_main: bool  # 是否主讲人（学生）
    gap_before: float  # 距离上一个片段结束的时间
    chars: list = field(default_factory=list)  # [[start, end, 文字], ...] 逐字时间

    def to_dict(self) -> dict:
        return asdict(self)


def _chars(utt: dict) -> list[list]:
    """一句话 → [[start, end, 文字(带上紧跟的标点)], ...]

    接口返回的"字"偶尔是多个字符（如字母数字），也可能是时间无效的空格，这里都要兜住。
    """
    text = utt["text"]
    words = [w for w in utt["words"] if w["text"].strip() and w["end"] > w["start"] >= 0]
    out: list[list] = []
    pos = 0
    for w in words:
        tok = w["text"].strip()
        at = text.find(tok, pos)
        if at < 0:  # 文本里找不到这个词：直接接上，不带标点
            out.append([w["start"], w["end"], tok])
            continue
        between = text[pos:at].strip()
        if between and out:
            out[-1][2] += between  # 两个词之间的标点挂到前一个词上
        out.append([w["start"], w["end"], tok])
        pos = at + len(tok)
    tail = text[pos:].strip()
    if tail and out:
        out[-1][2] += tail
    return out


def main_speaker(transcript: dict) -> str:
    c: Counter = Counter()
    for u in transcript["utterances"]:
        c[u["speaker"]] += sum(len(w["text"].strip()) for w in u["words"])
    return c.most_common(1)[0][0] if c else ""


def build_units(transcript: dict) -> list[Unit]:
    main = main_speaker(transcript)
    units: list[Unit] = []
    cur: list | None = None  # [start, end, text, speaker, chars]

    def flush() -> None:
        nonlocal cur
        if cur is not None:
            prev_end = units[-1].end if units else 0.0
            units.append(
                Unit(len(units), cur[0], cur[1], cur[2], cur[3], cur[3] == main, round(cur[0] - prev_end, 3), cur[4])
            )
            cur = None

    for u in transcript["utterances"]:
        for st, en, tx in _chars(u):
            if cur is not None and (cur[3] != u["speaker"] or st - cur[1] >= PAUSE_SPLIT):
                flush()
            if cur is None:
                cur = [st, en, tx, u["speaker"], [[st, en, tx]]]
            else:
                cur[1], cur[2] = en, cur[2] + tx
                cur[4].append([st, en, tx])
            if tx[-1] in PUNCT:
                flush()
        flush()
    return units
