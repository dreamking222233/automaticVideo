"""把学生读出的字逐个对到稿子上（字符级对齐）。

用途：①知道每个停顿发生在稿子的哪个位置，从而和同批其他学生比较节奏；
②统计每句稿子每个学生读了几遍（整批总览表）。
"""
from __future__ import annotations

import re

import numpy as np

_DROP = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’《》〈〉（）()\-—…·]|【[^】]*】")


def clean(text: str) -> str:
    """去掉标点、空白和【姓名】这类占位符，只留要对齐的字"""
    return _DROP.sub("", text)


def align(spoken: str, script: str) -> list[int | None]:
    """spoken 的每个字 → 它在 script 里的下标（对不上的为 None）。

    稿子两端允许不读（同一批里偶尔混有两篇稿），中间按编辑距离对齐。
    """
    n, m = len(spoken), len(script)
    if n == 0 or m == 0:
        return [None] * n
    MATCH, MIS, GAP = 2, -1, -1
    a = np.frombuffer(spoken.encode("utf-32-le"), dtype=np.uint32)
    b = np.frombuffer(script.encode("utf-32-le"), dtype=np.uint32)
    score = np.zeros((n + 1, m + 1), dtype=np.int32)
    score[1:, 0] = GAP * np.arange(1, n + 1)  # 稿子开头不读不扣分（第 0 行全 0）
    for i in range(1, n + 1):
        sub = np.where(b == a[i - 1], MATCH, MIS)
        diag = score[i - 1, :-1] + sub
        up = score[i - 1, 1:] + GAP
        row = np.maximum(diag, up)
        # 左方转移（跳过稿子里的字）需要按顺序传播
        prev = score[i, 0]
        out = score[i]
        for j in range(1, m + 1):
            v = row[j - 1]
            left = prev + GAP
            if left > v:
                v = left
            out[j] = v
            prev = v
    # 稿子结尾不读不扣分：从最后一行的最大值开始回溯
    j = int(np.argmax(score[n]))
    i = n
    res: list[int | None] = [None] * n
    while i > 0 and j > 0:
        s = score[i, j]
        if s == score[i - 1, j - 1] + (MATCH if a[i - 1] == b[j - 1] else MIS):
            res[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif s == score[i - 1, j] + GAP:
            i -= 1
        else:
            j -= 1
    return res
