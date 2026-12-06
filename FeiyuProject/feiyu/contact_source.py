"""照微信号的通讯录库抄名字：谁叫什么、是好友还是群里的人。

为什么要单独一层：
  名字不能靠窗口上读到的（群昵称、改过的昵称、读串一行，到她那儿就成了「老张」）。
  权威来源是微信自己的通讯录库 wechatauto_db/*/contact__contact.db，只读打开。

两件事都从这里出：
  - rebuild()：整张名单重抄一遍（加了新好友、改了备注之后跑）；
  - lookup()：只查一个人，收到陌生人的消息时当场认，不用等下一次重抄。
"""

from __future__ import annotations

from .home import home, project

import sqlite3
from pathlib import Path

DB_GLOB = "*/contact__contact.db"
ROOT = Path(project("wechatauto_db"))

# 微信自己造的号，不是人。她不该把它们当联系人。
SYSTEM = {
    "weixin": "微信团队",
    "filehelper": "文件传输助手",
    "notifymessage": "服务通知",
    "fmessage": "朋友推荐消息",
    "medianote": "语音记事本",
    "newsapp": "腾讯新闻",
}

# 她该怎么叫，按这个定（备注优先于昵称）。
# 2026-12-06 开源：原来这里写死了三个真实微信号和姓名，已清空。
# 想让她固定称呼谁，自己往这里加：{"wxid_xxx": "你希望她叫的名字"}
NAME_OVERRIDES: dict[str, str] = {}

# 谁是「我」、谁是「主人」。留空时按通讯录里的备注/昵称判断。
# 需要固定可以写：{"wxid_xxx": "self", "wxid_yyy": "owner"}
KIND_OVERRIDES: dict[str, str] = {}

# 通讯录里是真好友的（其余同一个群里的人算 group_member）。开源版留空。
FRIENDS: set[str] = set()


def db_paths(root: Path | str | None = None) -> list[Path]:
    base = Path(root) if root else ROOT
    return sorted(base.glob(DB_GLOB))


def _connect(path: Path) -> sqlite3.Connection:
    # 只读打开：不写、不改、不加锁；微信同时在写也照读
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    return con


def _name_of_row(row: sqlite3.Row) -> str:
    return NAME_OVERRIDES.get(str(row["username"])) or str(row["remark"] or "").strip() or str(row["nick_name"] or "").strip()


def lookup(username: str, root: Path | str | None = None) -> dict | None:
    """只认一个人：返回 {name, kind}，查不到返回 None。"""
    wanted = str(username or "").strip()
    if not wanted:
        return None
    if wanted in SYSTEM:
        return {"name": SYSTEM[wanted], "kind": "system"}

    for path in db_paths(root):
        try:
            con = _connect(path)
        except sqlite3.Error:
            continue
        try:
            row = con.execute(
                "SELECT username, alias, remark, nick_name, local_type FROM contact WHERE username = ?",
                (wanted,),
            ).fetchone()
            if row is not None:
                name = _name_of_row(row)
                nick = str(row["nick_name"] or "").strip()
                remark = str(row["remark"] or "").strip()
                if wanted.endswith("@chatroom"):
                    kind = "group"
                    name = name or "一个群"
                elif wanted.startswith("gh_"):
                    kind = "system"
                    name = name or "公众号"
                else:
                    kind = KIND_OVERRIDES.get(wanted) or ("friend" if wanted in FRIENDS else "person")
                out = {"name": name, "kind": kind}
                if nick and nick != name:
                    out["nick"] = nick
                if remark and remark != name:
                    out["remark"] = remark
                return out
            # 不是联系人，但可能是群里的人
            hit = con.execute(
                "SELECT c.username, c.nick_name, c.remark FROM chatroom_member m "
                "JOIN contact c ON c.id = m.member_id WHERE c.username = ? LIMIT 1",
                (wanted,),
            ).fetchone()
            if hit is not None and hit["username"]:
                name = NAME_OVERRIDES.get(str(hit["username"])) or str(hit["remark"] or "").strip() or str(
                    hit["nick_name"] or ""
                ).strip()
                if name:
                    return {"name": name, "kind": "group_member"}
        except sqlite3.Error:
            continue
        finally:
            con.close()
    return None


def rebuild(root: Path | str | None = None) -> dict:
    """整张名单重抄一遍，返回 {people, groups}（和 contacts.json 同构）。"""
    people: dict[str, dict] = {}
    groups: dict[str, str] = {}

    for path in db_paths(root):
        try:
            con = _connect(path)
        except sqlite3.Error:
            continue
        try:
            for row in con.execute("SELECT username, alias, remark, nick_name, local_type FROM contact"):
                username = str(row["username"] or "")
                if not username:
                    continue
                nick = str(row["nick_name"] or "").strip()
                remark = str(row["remark"] or "").strip()
                if username in SYSTEM or username.startswith("gh_"):
                    people[username] = {"name": SYSTEM.get(username) or (nick or "公众号"), "kind": "system"}
                    continue
                if username.endswith("@chatroom"):
                    groups[username] = remark or nick or "一个群"
                    continue
                name = NAME_OVERRIDES.get(username) or remark or nick
                if not name:
                    continue
                kind = KIND_OVERRIDES.get(username) or ("friend" if username in FRIENDS else "person")
                entry = {"name": name, "kind": kind}
                if nick and nick != name:
                    entry["nick"] = nick
                if remark and remark != name:
                    entry["remark"] = remark
                people[username] = entry

            for row in con.execute(
                "SELECT r.username AS room, c.username AS who, c.nick_name AS nick, c.remark AS remark "
                "FROM chatroom_member m "
                "JOIN chat_room r ON r.id = m.room_id "
                "LEFT JOIN contact c ON c.id = m.member_id"
            ):
                who = str(row["who"] or "")
                if not who or who in people:
                    continue
                name = NAME_OVERRIDES.get(who) or str(row["remark"] or "").strip() or str(row["nick"] or "").strip()
                if name:
                    people[who] = {"name": name, "kind": "group_member"}
        except sqlite3.Error:
            continue
        finally:
            con.close()

    return {"people": people, "groups": groups}


def signature(root: Path | str | None = None) -> tuple:
    """通讯录库有没有变过（db 和 wal 的大小 + 修改时间）。变了才值得重抄。"""
    marks = []
    for path in db_paths(root):
        for suffix in ("", "-wal"):
            target = Path(str(path) + suffix)
            try:
                stat = target.stat()
                marks.append((target.name, stat.st_size, int(stat.st_mtime)))
            except OSError:
                marks.append((target.name, 0, 0))
    return tuple(marks)