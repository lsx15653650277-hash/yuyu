"""项目的安装目录与运行数据路径。

默认以当前源码所在位置为准。启动时可用 FEIYU_HOME 指定安装目录，
用 FEIYU_PROJECT 指定 FeiyuProject 目录。
"""

from __future__ import annotations

import os
from pathlib import Path

_DEFAULT_HOME = Path(__file__).resolve().parents[2]
HOME = Path(os.environ.get("FEIYU_HOME") or _DEFAULT_HOME)
#: 代码所在的工程目录
PROJECT = Path(os.environ.get("FEIYU_PROJECT") or (HOME / "FeiyuProject"))
#: 她的运行数据（库、账本、上下文、额度）
DATA = PROJECT / "data"
#: 日志
LOGS = PROJECT / "logs"
#: 媒体、笔记
MEDIA = PROJECT / "media"
NOTES = PROJECT / "notes"
#: 人格、情绪、长期记忆的服务端状态
SERENE = HOME / "serene"
#: 她自己读的说明书
SKILLS = HOME / "skills"


def project(*parts: str) -> Path:
    return PROJECT.joinpath(*parts)


def data(*parts: str) -> Path:
    return DATA.joinpath(*parts)


def home(*parts: str) -> Path:
    return HOME.joinpath(*parts)


def describe() -> str:
    return f"HOME={HOME}  PROJECT={PROJECT}  DATA={DATA}"
