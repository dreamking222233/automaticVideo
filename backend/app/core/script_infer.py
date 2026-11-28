"""整批分析的第一步：没有原稿时，综合同一批所有学生的转写，还原出稿子原文。"""
from __future__ import annotations

from .. import config
from ..providers import ark_llm
from .units import Unit

SYSTEM = """你在帮少儿主持课整理朗读或讲故事表演的稿子。下面是同一批若干学生朗读【同一篇稿子】的录音转写。

转写的特点：
- "学生"是对着镜头朗读/表演的孩子；"其他人"多数是画外的老师，在提示、领读或纠正（偶尔老师的话会被误标成学生）。
- 学生会读错、口吃、读半句重来；同一句可能出现很多遍。
- 故事或口播里常带有角色感叹词（如"呦""咦""嗯""哎呀"）和剧情拟声词（如吹气"呼"、打喷嚏"阿嚏"等），语音识别本身也会有个别错字、同音字。

请综合所有人的内容，还原出这篇稿子的标准原文：
1. 按朗读顺序逐句输出，一句一条，带标点。
2. 每句以多数学生最终读顺的版本为准；老师领读的内容是很好的佐证；属于故事正文的角色感叹词、拟声词予以保留。
3. 因人而异的内容（学生自己的名字）用【姓名】占位。
4. 只输出稿子本身，不要包含老师的指令、闲话、口令（例如"预备三二一"）。"""

SCHEMA = {
    "type": "object",
    "properties": {"sentences": {"type": "array", "items": {"type": "string"}}},
    "required": ["sentences"],
    "additionalProperties": False,
}


def render_for_script(units: list[Unit]) -> str:
    lines, cur_role, buf = [], None, ""
    for u in units:
        role = "学生" if u.is_main else "其他人"
        if role != cur_role and buf:
            lines.append(f"{cur_role}：{buf}")
            buf = ""
        cur_role, buf = role, buf + u.text
    if buf:
        lines.append(f"{cur_role}：{buf}")
    return "\n".join(lines)


def infer_script(batch_units: list[list[Unit]]) -> tuple[list[str], dict]:
    parts = [f"===== 第 {i + 1} 个学生 =====\n{render_for_script(us)}" for i, us in enumerate(batch_units)]
    out, usage = ark_llm.chat_json(
        SYSTEM,
        "\n\n".join(parts),
        SCHEMA,
        schema_name="script",
        reasoning_effort=config.ARK_REASONING_EFFORT,
    )
    return [s.strip() for s in out["sentences"] if s.strip()], usage
