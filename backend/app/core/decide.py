"""剪辑决策：给定稿子和一条视频的片段列表，决定每个片段保留还是剪掉。

规则来自对用户 53 条手动剪辑的统计（见 analysis/）。
"""
from __future__ import annotations

from .. import config
from ..providers import ark_llm
from .units import Unit

REASONS = ["保留", "老师或旁人说话", "读错后重读", "没读完重来", "与稿子无关", "其他"]

SYSTEM = """你是少儿主持课与故事表演视频的剪辑师。视频里一个学生对着镜头朗读稿子或绘声绘色地讲故事，画外有老师。学生读错时会自己重读，或者老师提示、领读后学生再读一遍。

你会拿到：①这篇稿子的原文（若用户提供了示范音频，相关句子后还会附带【示范提示】）；②这条视频按时间顺序切好的片段列表，每个片段有编号、时间、与上一片段之间的停顿、说话人、文字。

任务：决定每个片段保留还是剪掉，使保留的片段按原顺序接起来，听上去就是学生顺畅且生动地完成了整篇朗读或故事表演。

剪辑规则（来自这位剪辑师一贯的做法）：
1. "其他人"的片段一律剪掉（老师的提示、领读、指令）。
2. 稿子里的每一处内容，只保留学生【最后一次读顺】的那一遍。之前读错的、读了半句停下的、口吃重来的、被打断的，全部剪掉。
3. 重读常常不是从句首开始，而是从句子中间某处接着重读。这时句子前半段保留早先读的那遍，从重读起点开始换成后面这遍——也就是把早先那遍里"从重读起点往后"的片段剪掉。接点只能落在片段边界上。
   【不能丢字】剪掉一个学生片段之前要确认：这个片段里属于稿子的内容，在后面保留的片段里都完整地重新读过。如果读错的字和它前面读对的字在同一个片段里（学生没有停顿就改口，例如片段"每年的二月、"后面紧接"四月二十三日是世界读书日"），剪掉它会连带丢掉"每年的"，那就整个片段保留，留下这个小口误。
4. 区分「真正无关的废话」与「故事表演声响/拟声词」：
   - 【必须保留的表演内容】视频常为少儿讲故事表演：贴合剧情与动作出现的**拟声词、象声词、吹气声**（例如读到"吹口气"后出现的"呼"、"噗"）、**角色笑声**（"哈哈哈哈哈"）、**打喷嚏及连贯蓄力发音**（例如"啊…啊…阿嚏/阿秋"是一体表演，除非后面整段推翻重读，否则不要把前面的蓄力音误判成废读剪断）、以及剧情中的**角色感叹/语气词**（"呦""咦""哎呀""嗯""哇""嘘"等）。即使整理出的文字稿里漏写了这些拟声词，只要它顺着剧情节奏出现且不是口误重来，**必须保留**！
   - 【必须剪掉的无关内容】脱离剧情与朗读的纯闲话（"好了""拜拜""重来""老师我忘了""我吃饱了"等）、录制口令（"预备，三二一""开始""站好"）、向老师求助或应答的话。说话人标注偶尔会错：标成"学生"但内容明显是老师提示、指令的，也要剪掉。
   - 【稿子可能不全】给你的稿子原文是整理出来的，可能缺句，或和这个学生手里的版本略有不同。学生朗读的内容即使在稿子里找不到，只要听起来是在朗读或表演（成句的书面语、拟声词或角色表达），就按正文对待并保留。
5. 最后读顺的那一遍，即使和稿子有个别出入（漏一两个字、换了字、语序不同、轻微口吃），也照样保留——不要因为不完美而剪掉。
6. 某处内容学生只读过一遍，即使读得不好也必须保留；成品宁可有瑕疵，也不能缺内容。
7. 稿子最后一句读完之后的内容（闲话、没读完的重复）剪掉。
8. 不调换顺序，不重复保留同一处内容。

输出：把全部片段按顺序划分成若干连续区间（from、to 都是片段编号，含两端），区间必须首尾相接、覆盖每一个片段。每个区间给出 keep（是否保留）、reason（原因类别）和 note（一句话说明，例如"第3句的第1遍，后面重读了"或"吹气拟声表演，予以保留"）。"""

SCHEMA = {
    "type": "object",
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "from": {"type": "integer"},
                    "to": {"type": "integer"},
                    "keep": {"type": "boolean"},
                    "reason": {"type": "string", "enum": REASONS},
                    "note": {"type": "string"},
                },
                "required": ["from", "to", "keep", "reason", "note"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["segments"],
    "additionalProperties": False,
}


def render_units(units: list[Unit]) -> str:
    lines = []
    for u in units:
        gap = f"(停顿{u.gap_before:.1f}s) " if u.gap_before >= 0.5 else ""
        lines.append(f"[{u.id}] {u.start:.1f}-{u.end:.1f} {gap}{'学生' if u.is_main else '其他人'}：{u.text}")
    return "\n".join(lines)


def render_script(script: list[str], sentence_notes: dict[int, str] | None = None) -> str:
    notes = sentence_notes or {}
    lines = []
    for i, s in enumerate(script):
        hint = notes.get(i)
        lines.append(f"{i + 1}. {s}" + (f"  【示范提示：{hint}】" if hint else ""))
    return "\n".join(lines)


def decide(
    units: list[Unit],
    script: list[str],
    *,
    sentence_notes: dict[int, str] | None = None,
) -> tuple[list[dict], dict]:
    """→ (每个片段的决定 [{id, keep, reason, note}], 用量)。没被模型覆盖到的片段默认保留并标记。"""
    user = f"【稿子原文】\n{render_script(script, sentence_notes)}\n\n【片段列表】\n{render_units(units)}"
    out, usage = ark_llm.chat_json(
        SYSTEM,
        user,
        SCHEMA,
        schema_name="decisions",
        reasoning_effort=config.ARK_REASONING_EFFORT,
    )
    decisions = [{"id": u.id, "keep": True, "reason": "保留", "note": "", "covered": False} for u in units]
    for seg in out["segments"]:
        for i in range(max(0, seg["from"]), min(len(units) - 1, seg["to"]) + 1):
            decisions[i].update(keep=seg["keep"], reason=seg["reason"], note=seg["note"], covered=True)
    return decisions, usage
