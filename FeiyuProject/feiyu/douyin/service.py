"""抖音文字阅读的三件事：扫目录、深读、再读。

对外只有三个动作，对应三个工具：

    scan   —— 拿一批作品，去重，压成一张短目录（不读图、不下视频、不拉全评论）
    read   —— 按她挑的编号读正文 + 部分评论；她点了图的才去碰图
    more   —— 下一批 / 读之前跳过的 / 追加评论 / 追加图片

所有额度都在这里先扣再干活；扣不动就不干，并且把「还剩多少」说清楚。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
import urllib.parse

from . import link as link_mod
from . import model, vision
from .client import DouyinClient, DouyinError, LoginRequired, ServiceUnavailable
from .config import load_config
from .store import DouyinStore, today_key

KIND_IMAGE = "images"
KIND_SCAN = "scan_calls"
KIND_READ = "read_calls"


class Result:
    """工具调用的返回：一段给她看的话 + 给测试/日志看的元数据。"""

    def __init__(self, text: str, meta: dict[str, Any] | None = None) -> None:
        self.text = text
        self.meta = meta or {}

    def as_dict(self) -> dict[str, Any]:
        return {"ok": True, "text": self.text, "meta": self.meta}


def parse_selection(token: str) -> tuple[str, list[int]] | None:
    """``001#1,3`` → ("001", [1, 3])；``001`` → ("001", [])。"""
    text = str(token or "").strip()
    if not text:
        return None
    if "#" in text:
        left, right = text.split("#", 1)
        indexs: list[int] = []
        for part in right.replace("，", ",").replace("、", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                index = int(part)
            except ValueError:
                continue
            if index > 0 and index not in indexs:
                indexs.append(index)
        return left.strip(), indexs
    return text, []


class DouyinService:
    def __init__(self, config: dict[str, Any] | None = None, store: DouyinStore | None = None,
                 client: DouyinClient | None = None) -> None:
        self.cfg = config or load_config()
        self.store = store or DouyinStore()
        self.client = client or DouyinClient(self.cfg)

    # ---------- 公共 ----------

    def _guard(self, *, need_login: bool = True) -> None:
        if not self.cfg.get("enabled"):
            raise DouyinError(
                "抖音阅读现在是关着的（配置项 enabled=false）。要开的话得主人改 "
                "data/douyin/config.json。",
                code="DISABLED",
            )
        try:
            self.client.health()
        except ServiceUnavailable:
            raise
        if need_login:
            status = self.client.login_status()
            logged_in = bool(status.get("logged_in"))
            uid = status.get("uid")
            # 实测：没有 cookies 时上游也会回 logged_in=true，但 uid=0。按 uid 判真伪，
            # 否则会带着「假登录」去打推荐流，白挨一次风控。
            if logged_in and str(uid).strip().isdigit() and int(str(uid).strip()) == 0:
                logged_in = False
                status = {**status, "reason": "uid=0，多半没有 cookies"}
            if not logged_in:
                reason = str(status.get("reason") or "").strip()
                raise LoginRequired(
                    "抖音还没登录（采集服务里没有有效 cookies）。"
                    "这一步要主人在电脑上扫码，我不能替你登，也不碰 cookie 文件。"
                    + (f"（上游说：{reason}）" if reason else ""),
                    code="LOGIN_REQUIRED",
                    )

    def quota_snapshot(self) -> dict[str, int]:
        limit = int(self.cfg["images"]["daily_limit"])
        used = self.store.used(KIND_IMAGE)
        return {"limit": limit, "used": used, "remaining": max(0, limit - used)}

    def quota_text(self) -> str:
        snap = self.quota_snapshot()
        mode = str(self.cfg["images"]["mode"])
        mode_text = {"path": "给路径自己看", "api": "转成文字", "off": "不读图"}.get(mode, mode)
        return (
            f"今天图片额度：{snap['used']}/{snap['limit']}，还剩 {snap['remaining']}"
            f"（模式：{mode_text}；单次最多 {self.cfg['images']['per_call_limit']} 张）"
        )

    # ---------- 扫目录 ----------

    def scan(self, author: str | None = None, want: int | None = None) -> Result:
        self._guard()
        cfg = self.cfg
        source = "user" if author else str(cfg["scan"]["source"])
        if source == "user" and not author:
            raise DouyinError("要按作者扫，得给我作者的 sec_uid 或主页链接。", code="NO_AUTHOR")

        # 扫描不限额：只留一个流水数，主人要看「今天扫了几次」用得上
        self.store.bump(KIND_SCAN, 1)

        target = max(1, int(want or cfg["scan"]["target_items"]))
        page_size = max(1, int(cfg["scan"]["page_size"]))
        max_pages = max(1, int(cfg["scan"]["max_pages"]))
        window = max(0, int(cfg["scan"]["dedupe_window_hours"]))

        picked: list[dict[str, Any]] = []
        dup = 0
        pages_read = 0
        notes: list[str] = []

        if source == "user":
            try:
                items = self.client.user_posts(str(author), target)
            except DouyinError as exc:
                self.store.log_event("scan_failed", f"user={author} {exc}")
                raise
            pages_read = 1
            for aweme in items:
                item = model.normalize_work(aweme)
                if not item["aweme_id"]:
                    continue
                if self.store.seen_recently(item["aweme_id"], window) or any(
                    p["aweme_id"] == item["aweme_id"] for p in picked
                ):
                    dup += 1
                    continue
                picked.append(item)
                if len(picked) >= target:
                    break
        else:
            base = self.store.next_refresh_index("feed", None)
            index = base
            empty_pages = 0
            for _ in range(max_pages):
                try:
                    page = self.client.feed(page_size, index)
                except DouyinError as exc:
                    if picked:
                        notes.append(f"第 {pages_read + 1} 页没拉到（{exc}），先给你已经拿到的。")
                        break
                    self.store.log_event("scan_failed", str(exc))
                    raise
                pages_read += 1
                index += 1
                awemes = model.items_from_page(page)
                if not isinstance(awemes, list) or not awemes:
                    empty_pages += 1
                    if empty_pages >= 2 or not picked:
                        break
                    continue
                empty_pages = 0
                for aweme in awemes:
                    if not isinstance(aweme, dict):
                        continue
                    item = model.normalize_work(aweme)
                    if not item["aweme_id"]:
                        continue
                    if self.store.seen_recently(item["aweme_id"], window):
                        dup += 1
                        continue
                    if any(p["aweme_id"] == item["aweme_id"] for p in picked):
                        dup += 1
                        continue
                    picked.append(item)
                    if len(picked) >= target:
                        break
                if len(picked) >= target:
                    break
            self.store.save_refresh_index("feed", None, index)

        if not picked:
            if dup:
                return Result(
                    f"这一批没有新东西：翻到的 {pages_read} 页里，{dup} 条最近都看过了。"
                    "想再看老作品的话，把 scan.dedupe_window_hours 调小，或者隔一天再来。",
                    {"kind": "scan", "items": 0, "duplicates": dup, "pages": pages_read},
                )
            return Result(
                "这一批什么都没拿到。可能是推荐流这会儿空了，或者上游刚被限制。"
                "过一会儿再试；要是连续这样，得主人看一眼采集服务。",
                {"kind": "scan", "items": 0, "duplicates": dup, "pages": pages_read},
            )

        batch_id = datetime.now().strftime("%Y%m%d%H%M%S")
        self.store.new_batch(batch_id)
        for seq, item in enumerate(picked, start=1):
            self.store.add_catalog(batch_id, seq, item["aweme_id"])
            self.store.remember_work({k: v for k, v in item.items() if not k.startswith("_")})
            item["seq"] = seq

        text = render_catalog(picked, dup, pages_read, notes, self.quota_text())
        return Result(text, {
            "kind": "scan",
            "batch": batch_id,
            "items": len(picked),
            "duplicates": dup,
            "pages": pages_read,
            "ids": [item["aweme_id"] for item in picked],
        })

    # ---------- 深读 ----------

    def read(self, works: list[str], comments: int | None = None) -> Result:
        self._guard()
        cfg = self.cfg
        selections: list[tuple[str, list[int]]] = []
        bad: list[str] = []
        for token in works:
            parsed = parse_selection(token)
            if not parsed:
                continue
            aweme_id = self.store.resolve(parsed[0])
            if not aweme_id:
                bad.append(parsed[0])
                continue
            selections.append((aweme_id, parsed[1]))

        limit = max(1, int(cfg["read"]["per_call_limit"]))
        if len(selections) > limit:
            return Result(
                f"一次最多深读 {limit} 件，你给了 {len(selections)} 件。挑几件，剩下的下一轮再读。",
                {"kind": "read", "refused": "too_many"},
            )
        if not selections:
            return Result(
                "这几个编号我这儿对不上：{}。可能是上一批目录过期了，先 douyin_feed_scan 再看一眼。".format(
                    "、".join(bad) or "（空）"
                ),
                {"kind": "read", "unknown": bad},
            )

        # 读正文不限额；只有读图有每日额度（在 _read_one 里扣）
        self.store.bump(KIND_READ, len(selections))

        sections: list[str] = []
        note_lines: list[str] = []
        if bad:
            note_lines.append("这几个编号对不上，跳过了：" + "、".join(bad))

        for aweme_id, wanted_images in selections:
            try:
                section = self._read_one(aweme_id, wanted_images, comments)
            except DouyinError as exc:
                note_lines.append(f"{aweme_id} 没读成：{exc}")
                continue
            if section:
                sections.append(section)

        head = f"读了 {len(sections)} 件 · {self.quota_text()}"
        lines = [head, ""]
        if note_lines:
            lines.extend(note_lines)
            lines.append("")
        lines.extend(sections)
        return Result("\n".join(lines).strip(), {
            "kind": "read",
            "items": len(sections),
            "ids": [s[0] for s in selections],
            "quota": self.quota_snapshot(),
        })

    def read_link(self, text: str, comments: int | None = None) -> Result:
        """主人从微信里甩来一条抖音分享链接：解析成作品，然后按深读的方式读一遍。"""
        self._guard()
        raw = str(text or "").strip()
        if not raw:
            return Result(
                "链接是空的。让主人把抖音里「分享 → 复制链接」的整段发过来。",
                {"kind": "link", "error": "empty"},
            )
        try:
            aweme_id, how = link_mod.resolve(raw)
        except link_mod.LinkError as exc:
            self.store.log_event("link_failed", str(exc))
            return Result(f"这个链接我没读成：{exc}", {"kind": "link", "error": str(exc)})

        self.store.bump(KIND_READ, 1)

        try:
            section = self._read_one(aweme_id, [], comments)
        except DouyinError as exc:
            return Result(f"链接解析到了（{aweme_id}），但读正文失败：{exc}", {
                "kind": "link", "id": aweme_id, "error": str(exc),
            })

        head = f"这条链接读到了（{how}）· {self.quota_text()}"
        return Result("\n".join([head, "", section]), {
            "kind": "link",
            "id": aweme_id,
            "quota": self.quota_snapshot(),
        })

    def work_link(self, token: str) -> Result:
        """把目录里的编号换成一个能直接发到微信的抖音链接（不读、不扣额度）。"""
        parsed = parse_selection(str(token or "").strip())
        if not parsed:
            return Result(
                "编号要写成像 001 这样。",
                {"kind": "link_of", "error": "bad_number"},
            )
        aweme_id = self.store.resolve(parsed[0])
        if not aweme_id:
            return Result(
                f"{parsed[0]} 这个编号对不上了（可能是上一批目录）。先扫一批再看。",
                {"kind": "link_of", "error": "unknown_number"},
            )
        known = self.store.get_work(aweme_id)
        title = ""
        if isinstance(known, dict):
            title = str(known.get("title") or "")
        link = self.share_url(aweme_id)
        text = link if not title else f"{title}\n{link}"
        return Result(text, {"kind": "link_of", "id": aweme_id, "url": link})

    def share_url(self, aweme_id: str) -> str:
        """拿这条作品的「分享链接」：手机上打开会直接跳抖音看原视频。

        优先用上游给的 ``share_info.share_url``——那是抖音自己生成的分享地址
        （带 share_sign / mid），手机上打开就是这条作品，点「打开抖音」直接进 App。
        缓存里的签名过期了（``ts`` 超过半天）就重新取一次详情；取不到就退回
        iesdouyin 的通用分享页，宁可少点信息也不要给一个打不开的地址。
        """
        cached = self.store.cached_detail(aweme_id, int(self.cfg["read"]["cache_ttl_minutes"]))
        share = _share_of(cached)
        if share and _share_fresh(share):
            return share
        try:
            detail = self.client.video_detail(aweme_id)
        except DouyinError:
            return share or _share_fallback(aweme_id)
        if not isinstance(detail, dict):
            return share or _share_fallback(aweme_id)
        try:
            self.store.cache_detail(aweme_id, detail)
        except Exception:  # noqa: BLE001 - 缓存写不进去不影响给链接
            pass
        return _share_of(detail) or _share_fallback(aweme_id)

    def _read_one(self, aweme_id: str, wanted_images: list[int], comments: int | None) -> str:
        cfg = self.cfg
        ttl = int(cfg["read"]["cache_ttl_minutes"])
        comment_limit = int(comments if comments is not None else cfg["read"]["comments"])
        comment_limit = max(0, min(comment_limit, 50))

        detail = self.store.cached_detail(aweme_id, ttl)
        if detail is None:
            detail = self.client.video_detail(aweme_id)
            self.store.cache_detail(aweme_id, detail)

        item = model.normalize_work(detail)
        title = item["title"] or "（这件没写标题）"
        seq = self.store.seq_of(aweme_id)
        head = f"【{seq:03d} · {title}】{item['kind']}" if seq else f"【{title}】{item['kind']}"

        comment_rows: list[dict[str, Any]] = []
        if comment_limit:
            cached = self.store.cached_comments(aweme_id, comment_limit, ttl)
            if cached is None:
                raw_comments = self.client.video_comments(
                    aweme_id, comment_limit, bool(cfg["read"]["include_replies"])
                )
                raw_comments = raw_comments[:comment_limit]
                self.store.cache_comments(aweme_id, raw_comments, comment_limit)
                cached = raw_comments
            comment_rows = [model.describe_comment(entry) for entry in cached if isinstance(entry, dict)]

        meta_lines = [
            "作者：{} ｜ 赞 {} · 评 {} · 文 {} 字{}".format(
                item["author"] or "?",
                model.human_count(item["digg"]),
                model.human_count(item["comment_count"]),
                item["text_len"],
                f" · 图 {item['image_count']}" if item["image_count"] else "",
            )
        ]
        body = model.clean_text(item["desc"]) or "（正文是空的，只有标题）"
        meta_lines.append("")
        meta_lines.append(body)
        if item["kind"] == "视频":
            meta_lines.append("")
            meta_lines.append("（视频只看文案，不看画面、不下媒体。）")

        if comment_rows:
            meta_lines.append("")
            meta_lines.append(f"评论（{len(comment_rows)} 条）：")
            for row in comment_rows:
                line = f"· {row['user']}（{model.human_count(row['digg'])} 赞）：{model.clip(row['text'], 120)}"
                meta_lines.append(line)
                for reply in row.get("replies") or []:
                    meta_lines.append(f"   ↳ {reply['user']}：{model.clip(reply['text'], 80)}")

        if wanted_images:
            meta_lines.append("")
            meta_lines.extend(self._read_images(aweme_id, item["image_count"], wanted_images))
        elif item["image_count"]:
            meta_lines.append("")
            meta_lines.append(
                f"（这件有 {item['image_count']} 张图，你没点，就没读。想看哪张就 编号#{'1,3'} 这样要是。）"
            )

        self.store.mark_read(aweme_id)
        return "\n".join([head, *meta_lines])

    def _read_images(self, aweme_id: str, image_count: int, wanted: list[int]) -> list[str]:
        cfg = self.cfg
        mode = str(cfg["images"]["mode"])
        if mode == "off":
            return ["（图片阅读现在是关的，要主人把 images.mode 打开。）"]
        if image_count <= 0:
            return ["（这件没有图。）"]

        per_call = max(1, int(cfg["images"]["per_call_limit"]))
        wanted = [index for index in dict.fromkeys(wanted) if 0 < index <= image_count][:per_call]
        if not wanted:
            return [f"（这件只有 {image_count} 张图，你要的序号对不上。）"]

        detail = self.store.cached_detail(aweme_id, int(cfg["read"]["cache_ttl_minutes"])) or {}
        urls = model.image_urls(detail)
        lines = [f"图片（这件共 {image_count} 张，这次读 {', '.join(str(i) for i in wanted)}）："]
        snap = self.quota_snapshot()
        if snap["remaining"] <= 0:
            lines.append(f"　今天的图片额度用完了（{snap['used']}/{snap['limit']}），这张先记着，明天再读。")
            return lines

        for index in wanted:
            url = urls[index - 1] if index - 1 < len(urls) else ""
            key = vision.cache_key(aweme_id, index, url)
            cached = self.store.cached_image(key)
            if cached:
                lines.append(f"　图{index}（缓存过，不再花额度）：" + _image_line(cached, mode))
                continue
            if not url:
                lines.append(f"　图{index}：没给地址，读不到。")
                continue

            allowed, _used = self.store.consume(KIND_IMAGE, 1, int(cfg["images"]["daily_limit"]))
            if not allowed:
                lines.append(f"　图{index}：额度不够了，这张留着下次。")
                self.store.log_event("image_blocked", f"{aweme_id}#{index}")
                break
            try:
                path, _ctype = vision.download(
                    url,
                    aweme_id,
                    index,
                    timeout=float(cfg["service"]["timeout_sec"]),
                    max_bytes=int(cfg["images"]["max_bytes"]),
                )
                if mode == "api":
                    description = vision.describe_via_api(path, cfg["vision"])
                    self.store.cache_image(
                        key, aweme_id, index, url,
                        file_path=str(path), description=description, mode="api",
                    )
                    lines.append(f"　图{index}：{description}")
                else:
                    self.store.cache_image(key, aweme_id, index, url, file_path=str(path), mode="path")
                    lines.append(f"　图{index} → {path}（用 read_image 看）")
            except DouyinError as exc:
                # 没看成就不该算她的额度
                self.store.refund(KIND_IMAGE, 1)
                self.store.log_event("image_failed", f"{aweme_id}#{index} {exc}")
                lines.append(f"　图{index}：没读成（{exc}）")
        return lines

    # ---------- 追加 ----------

    def more(self, mode: str, works: list[str] | None = None, images: list[str] | None = None,
             comments: int | None = None) -> Result:
        mode = str(mode or "").strip().lower()
        if mode in {"next", "more", "下一批"}:
            return self.scan(want=None)
        if mode in {"skipped", "跳过", "没读"}:
            candidates = self.store.unread(max(1, int(self.cfg["read"]["per_call_limit"])))
            if not candidates:
                return Result("没有「看到过但没读」的作品了。要新的就 mode=next，要追加就看 comments / images。")
            return self.read([row["aweme_id"] for row in candidates])
        if mode in {"comments", "评论"}:
            if not works:
                return Result("追加评论得说是哪几件，比如 works=[\"002\"]。")
            return self._more_comments(works, comments)
        if mode in {"images", "图片"}:
            tokens = images or works or []
            if not tokens:
                return Result("追加图片得说是哪件、哪几张，比如 images=[\"002#3,5\"]。")
            return self.read(tokens)
        return Result("mode 只认 next / skipped / comments / images 这四个。")

    def _more_comments(self, works: list[str], comments: int | None) -> Result:
        self._guard()
        cfg = self.cfg
        ids: list[str] = []
        for token in works:
            parsed = parse_selection(token)
            if not parsed:
                continue
            aweme_id = self.store.resolve(parsed[0])
            if aweme_id:
                ids.append(aweme_id)
        if not ids:
            return Result("这几个编号对不上，先 douyin_feed_scan 再看一眼。")
        limit = max(1, int(cfg["read"]["per_call_limit"]))
        ids = ids[:limit]
        self.store.bump(KIND_READ, len(ids))

        want = int(comments or (int(cfg["read"]["comments"]) * 2))
        want = max(1, min(want, 50))
        blocks: list[str] = []
        for aweme_id in ids:
            try:
                raw = self.client.video_comments(aweme_id, want, bool(cfg["read"]["include_replies"]))[:want]
            except DouyinError as exc:
                blocks.append(f"{aweme_id}：评论没拉到（{exc}）")
                continue
            self.store.cache_comments(aweme_id, raw, want)
            rows = [model.describe_comment(entry) for entry in raw if isinstance(entry, dict)]
            lines = [f"【{aweme_id}】追加评论 {len(rows)} 条："]
            for row in rows:
                lines.append(f"· {row['user']}（{model.human_count(row['digg'])} 赞）：{model.clip(row['text'], 120)}")
                for reply in row.get("replies") or []:
                    lines.append(f"   ↳ {reply['user']}：{model.clip(reply['text'], 80)}")
            if not rows:
                lines.append("（这条下面没有能读到的评论。）")
            blocks.append("\n".join(lines))
        return Result("\n\n".join(blocks), {"kind": "more_comments", "ids": ids})


def _image_line(cached: dict[str, Any], mode: str) -> str:
    if cached.get("description"):
        return str(cached["description"])
    if cached.get("file_path"):
        return f"{cached['file_path']}（用 read_image 看）"
    return "（缓存记录是空的）"


def _share_of(detail: dict[str, Any] | None) -> str:
    """作品详情里的分享地址（抖音自己生成的，带 share_sign / mid）。"""
    if not isinstance(detail, dict):
        return ""
    info = detail.get("share_info") or {}
    if not isinstance(info, dict):
        return ""
    url = str(info.get("share_url") or "").strip()
    return url if url.startswith("http") else ""


def _share_fresh(url: str, max_age_hours: int = 12) -> bool:
    """``ts`` 太老就别发：签名过期以后手机上点开会说「链接已失效」。"""
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        stamp = int(float((query.get("ts") or ["0"])[0]))
        if stamp <= 0:
            return False
        age = (datetime.now() - datetime.fromtimestamp(stamp)).total_seconds()
    except (TypeError, ValueError, OSError):
        return False
    return age < max_age_hours * 3600


def _share_fallback(aweme_id: str) -> str:
    """通用分享页：没有签名也能打开，只是要点一下「打开抖音」。"""
    return f"https://www.iesdouyin.com/share/video/{aweme_id}/"


def render_catalog(items: list[dict[str, Any]], dup: int, pages: int, notes: list[str],
                   quota_text: str) -> str:
    lines = [
        f"抖音目录 · {len(items)} 条（翻 {pages} 页，跳过 {dup} 条最近看过的）",
        quota_text,
        "",
    ]
    for item in items:
        seq = f"{int(item.get('seq', 0)):03d}"
        tail = " ｜ 赞 {} · 评 {} ｜ 文 {} 字".format(
            model.human_count(item.get("digg")),
            model.human_count(item.get("comment_count")),
            int(item.get("text_len") or 0),
        )
        if item.get("image_count"):
            tail += f" ｜ 图 {item['image_count']}"
        title = model.clip(item.get("title") or "（没写标题）", model.MAX_TITLE)
        lines.append(f"{seq} [{item.get('kind')}] {title}{tail}")
    if notes:
        lines.append("")
        lines.extend(f"· {note}" for note in notes)
    lines.append("")
    lines.append("要读哪件：douyin_feed_read(works=[\"001\", \"002#1,3\"])；"
                 "要下一批：douyin_feed_more(mode=\"next\")。")
    return "\n".join(lines)
