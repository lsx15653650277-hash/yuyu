"""表情：微信自带的小黄脸走文本代码，收藏的表情包走图片。

为什么分两种：
    小黄脸    微信自己认识的代码，比如 [微笑]、[呲牙]。发文本时客户端把它
              渲染成表情，跟我们发别的字没有区别——最稳，不需要点任何面板。
    表情包    收藏的 gif/png，存在 media/stickers 下，发出去是"图片"气泡，
              动图照样会动；但它不是微信的"表情"气泡，进不了对方的表情库。

她不认识的代码不硬发：微信认不出来就会把 [某某] 原样显示成一行字，很难看。
所以这里有一份白名单，只放常见的那些。
"""

from __future__ import annotations

import re

# 微信客户端认得的常见小黄脸。名字必须和微信里的一字不差。
EMOJI = {
    "微笑", "撇嘴", "色", "发呆", "得意", "流泪", "害羞", "闭嘴", "睡", "大哭",
    "尴尬", "发怒", "调皮", "呲牙", "惊讶", "难过", "酷", "冷汗", "抓狂", "吐",
    "偷笑", "愉快", "白眼", "傲慢", "饥饿", "困", "惊恐", "流汗", "憨笑", "悠闲",
    "奋斗", "咒骂", "疑问", "嘘", "晕", "折磨", "衰", "骷髅", "敲打", "再见",
    "擦汗", "抠鼻", "鼓掌", "坏笑", "左哼哼", "右哼哼", "哈欠", "鄙视", "委屈",
    "快哭了", "阴险", "亲亲", "可怜", "笑脸", "生病", "脸红", "破涕为笑", "恐惧",
    "失望", "无语", "嘿哈", "捂脸", "奸笑", "机智", "皱眉", "耶", "吃瓜", "加油",
    "汗", "天啊", "翻白眼", "666", "让我看看", "叹气", "苦涩", "裂开", "好的",
    "握手", "胜利", "抱拳", "勾引", "拳头", "OK", "合十", "强", "弱", "玫瑰",
    "凋谢", "爱心", "心碎", "蛋糕", "礼物", "太阳", "月亮", "咖啡", "啤酒", "烟花",
}

EMOJI_MARK = re.compile(r"\[\[表情(?!包)[：: ]?([^\[\]]{1,12})\]\]")
PACK_MARK = re.compile(r"\[\[表情包[：: ]?([^\[\]]{1,40})\]\]")


def emoji_code(name: str) -> str:
    """「微笑」→「[微笑]」；不认识的返回空串（宁可不发，也别让微信显示方括号）。"""
    wanted = (name or "").strip().strip("[]")
    if wanted in EMOJI:
        return f"[{wanted}]"
    return ""


def parse_emoji_marker(text: str) -> tuple[str, str]:
    """把 [[表情 微笑]] 换成微信认识的 [微笑]。

    返回（处理后的正文, 用掉的表情名 or 空）。不认识的名字直接摘掉，不留在正文里。
    """
    body = str(text or "")
    used = ""
    if not EMOJI_MARK.search(body):
        return body, ""

    def repl(match: re.Match[str]) -> str:
        nonlocal used
        name = match.group(1).strip()
        code = emoji_code(name)
        if code:
            used = used or name
        return code  # 不认识的名字换成空串：绝不让它以 [xx] 的样子漏到微信里

    body = EMOJI_MARK.sub(repl, body)
    return re.sub(r"[ \t]{2,}", " ", body).strip(), used


def parse_pack_marker(text: str) -> tuple[str, str]:
    """把 [[表情包 猫猫]] 摘出来。返回（去掉标记的正文, 名字 or 空）。"""
    body = str(text or "")
    match = PACK_MARK.search(body)
    if not match:
        return body, ""
    cleaned = PACK_MARK.sub("", body)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip(), match.group(1).strip()