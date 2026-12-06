"""抖音文字阅读 —— 只读、限额、可回滚。

对外三件事：扫目录（douyin_feed_scan）、深读（douyin_feed_read）、
追加（douyin_feed_more）。写的操作（点赞/评论/私信/发布）在这套代码里不存在。

设计说明见 ``文档/系统/抖音文字阅读.md``。
"""

from __future__ import annotations

from .service import DouyinService, parse_selection

__all__ = ["DouyinService", "parse_selection"]
