"""把模型输出收拾成「微信里能看的样子」。

模型天生爱写 Markdown：`**加粗**`、`## 标题`、`- 列表`。微信一条都不渲染，
发出去就是一堆星号和井号，看着像故障。

这里只做格式化，不改内容、不截断——删字会丢信息，那是另一回事。
"""

from __future__ import annotations

import re

_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\n?(.*?)```", re.S)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_BOLD_ALT = re.compile(r"__(.+?)__", re.S)
_ITALIC = re.compile(r"\*([^*\n]+?)\*")
_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]*", re.M)
_QUOTE = re.compile(r"^[ \t]*>[ \t]?", re.M)
_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+", re.M)
_HRULE = re.compile(r"^[ \t]*(\*\s*){3,}$|^[ \t]*(-\s*){3,}$|^[ \t]*(_\s*){3,}$", re.M)
_BLANKS = re.compile(r"\n{3,}")


def for_wechat(text: str) -> str:
    """去掉微信不认的 Markdown 标记，保留语义。"""
    if not text:
        return ""

    result = str(text).replace("\r\n", "\n").replace("\r", "\n")

    # 代码块：保留内容，去掉围栏
    result = _FENCE.sub(lambda m: m.group(1).strip("\n"), result)
    result = _INLINE_CODE.sub(r"\1", result)

    # 分隔线整行删掉
    result = _HRULE.sub("", result)

    # 加粗 / 斜体：只脱标记，不动文字
    result = _BOLD.sub(r"\1", result)
    result = _BOLD_ALT.sub(r"\1", result)
    result = _ITALIC.sub(r"\1", result)

    # 标题 / 引用 / 列表符号
    result = _HEADING.sub("", result)
    result = _QUOTE.sub("", result)
    result = _BULLET.sub("· ", result)

    # 连续空行压成一个空行
    result = _BLANKS.sub("\n\n", result)

    return result.strip()
