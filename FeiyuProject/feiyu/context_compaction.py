"""鱼娘上下文系统的执行层（桥接侧）。

分工：
* 插件 feiyu-context 只负责「把核心区挂进系统提示」和「记下她的修改意图」。
* 这个模块是 core.json 唯一的写者，负责合并补丁、执行重写、拍快照、判断停车。
* DSH 自己的会话文件和压缩机制不在本模块的职责范围内。

它不调用模型，全部是本地读写。
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CONTEXT_WINDOW = 950000
# 上下文警报合集：到这几条线才发信号，平时不吭声。
DEFAULT_WARNING_RATIO = 0.70
DEFAULT_HIGH_RATIO = 0.80
DEFAULT_REDLINE_RATIO = 0.90

ENTRIES_MAX = 160
PATCH_MAX = 10
REWRITE_PER_24H = 3
# 单次改动超过这个比例就得要口令。
AUTH_RATIO = 0.15
# 24 小时累计换掉核心区一半 → 硬封，没有授权通道。
CUMULATIVE_RATIO = 0.50
AUTH_TTL_SECONDS = 1800
SNAPSHOT_BUDGET_BYTES = 50 * 1024 * 1024
IDLE_MERGE_SECONDS = 3600.0
# 2026-11-23：补丁不能挂太久。她自己写的修订要是几分钟还看不见，
# 她只会得出一个结论——「我写不进去」。所以再加两条并的时机。
PATCH_MERGE_EAGER = 4
PATCH_MAX_AGE_SECONDS = 3600.0
SNAPSHOT_MIN_INTERVAL = 60.0

# 指数稀释：每往上一档，间隔大约翻倍；最老的那一档永远留一份。
SNAPSHOT_LADDER = (
    (3600.0, 600.0),          # 最近 1 小时：10 分钟
    (6 * 3600.0, 1800.0),     # 6 小时内：30 分钟
    (24 * 3600.0, 7200.0),    # 一天内：2 小时
    (3 * 86400.0, 6 * 3600.0),  # 三天内：6 小时
    (7 * 86400.0, 86400.0),   # 一周内：1 天
    (30 * 86400.0, 7 * 86400.0),  # 一个月内：1 周
    (182 * 86400.0, 30 * 86400.0),  # 半年内：1 个月
    (float("inf"), 90 * 86400.0),  # 更早：一个季度
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _read_json(path: Path, fallback: Any = None) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return fallback


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf-8")
    temporary.replace(path)


def local_first_person(text: str) -> str:
    """保守的本地第一人称转换，不调用模型。

    只改明确的叙述主语，避免把人物关系词和事实内容机械替换掉。
    """

    value = " ".join(str(text or "").split()).strip()
    if not value:
        return ""
    replacements = (
        ("鲸鱼娘记得", "我记得"),
        ("鱼娘记得", "我记得"),
        ("她记得", "我记得"),
        ("鲸鱼娘答应", "我答应"),
        ("鱼娘答应", "我答应"),
        ("她答应", "我答应"),
        ("鲸鱼娘认为", "我认为"),
        ("鱼娘认为", "我认为"),
        ("她认为", "我认为"),
        ("鲸鱼娘想", "我想"),
        ("鱼娘想", "我想"),
        ("她想", "我想"),
        ("鲸鱼娘", "我"),
        ("鱼娘", "我"),
    )
    for old, new in replacements:
        value = value.replace(old, new)
    return value


class ContextCompactor:
    """核心区的写者、快照的维护者、停车的判断者。"""

    def __init__(
        self,
        *,
        root: str | Path,
        session_id: str,
        live_turn_file: str | Path,
        context_window: int | None = None,
        session_file: str | Path | None = None,
    ) -> None:
        self.root = Path(root)
        self.dir = self.root / "data" / "context"
        self.snapshot_dir = self.dir / "snapshots"
        self.request_dir = self.dir / "requests"
        self.core_path = self.dir / "core.json"
        self.patches_path = self.dir / "patches.json"
        self.state_path = self.dir / "state.json"
        self.policy_path = self.dir / "policy.json"
        self.auth_path = self.dir / "pending-auth.json"
        # 上一轮真正进系统提示的那份核心区 = 「缓存里那一份」，大修拿它当基准
        self.rendered_path = self.dir / "rendered.json"
        self.log_path = self.root / "logs" / "context.jsonl"
        self.live_turn_file = Path(live_turn_file)
        self.session_file = Path(session_file) if session_file else None
        self.session_id = session_id
        self.context_window = int(context_window or DEFAULT_CONTEXT_WINDOW)
        self._last_snapshot_at = 0.0
        for path in (self.dir, self.snapshot_dir, self.request_dir, self.log_path.parent):
            path.mkdir(parents=True, exist_ok=True)

    # ---------- 策略与状态 ----------

    def policy(self) -> dict[str, Any]:
        raw = _read_json(self.policy_path, {})
        value = raw if isinstance(raw, dict) else {}
        return {
            "context_window": max(1, int(value.get("context_window") or self.context_window)),
            "warning_ratio": min(0.95, max(0.30, float(value.get("warning_ratio") or DEFAULT_WARNING_RATIO))),
            "high_ratio": min(0.97, max(0.40, float(value.get("high_ratio") or DEFAULT_HIGH_RATIO))),
            "redline_ratio": min(0.99, max(0.50, float(value.get("redline_ratio") or DEFAULT_REDLINE_RATIO))),
            "entries_max": max(1, int(value.get("entries_max") or ENTRIES_MAX)),
            "auth_ratio": min(0.90, max(0.01, float(value.get("auth_ratio") or AUTH_RATIO))),
            "cumulative_ratio": min(0.99, max(0.10, float(value.get("cumulative_ratio") or CUMULATIVE_RATIO))),
            "rewrite_per_24h": max(0, int(value.get("rewrite_per_24h", REWRITE_PER_24H))),
        }

    def _latest_prompt_tokens(self) -> int | None:
        ledger = self.root / "data" / "wallet.jsonl"
        try:
            lines = ledger.read_text("utf-8").splitlines()
        except Exception:
            return None
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("session") != self.session_id:
                continue
            total = int(row.get("hit") or 0) + int(row.get("miss") or 0)
            if total > 0:
                return total
        return None

    def calibrated_window(self) -> int:
        """窗口大小以模型配置为准，不再拿「压缩点」反推（2026-12-06 修）。

        为什么不再反推：调用方只能看见「这一轮 token 掉了一半」，分不清
        是她自己按的 /compact、我们 90% 线按的、还是 DSH 自己压的。旧实现
        按写死的 0.60 去除，一次自动压缩就把窗口记成真实值的 1.67 倍；
        90% 线永远够不着，auto_compact_due 变成死开关。
        模型配置（data/model.json 的 contextWindow）才是声明值，它没写时才
        退回 policy 的默认窗口。旧 state.json 里的 measured_window 不再读取：
        那可能是被 0.60 污染过的数，ignore 比信它安全。
        """
        # 先问「这个模型能吃多少」——换模型之后这个数会变，
        # 写死常量必然错一边（2026-11-26 就是按 100 万算、实际只吃 26 万）。
        try:
            from .modelconfig import context_window as _model_window

            measured = _model_window(default=int(self.policy()["context_window"]))
            if measured > 0:
                return int(measured)
        except Exception:  # noqa: BLE001
            pass
        return int(self.policy()["context_window"])

    def note_compaction(self, before_tokens: int, threshold_ratio: float | None = None) -> None:
        """观测到一次压缩：只记日志，不再拿它反推窗口（2026-12-06 修）。

        参数保留只是为了不破坏 bridge 的调用点。真实阈值不在这里——她可以
        在任何占用时手动 /compact，bridge 也分不清是谁压的；用一个不知道
        阈值的点反推窗口，只会把下一次的线越推越高。窗口直接信模型配置，
        见 calibrated_window()。
        """
        self.log(
            event="window-calibration-skipped",
            before=int(before_tokens or 0),
            threshold=threshold_ratio,
        )

    def status(self) -> dict[str, Any]:
        policy = self.policy()
        window = self.calibrated_window()
        tokens = self._latest_prompt_tokens()
        ratio = None if tokens is None else min(1.0, tokens / window)
        if ratio is None:
            tier = "unknown"
        elif ratio >= policy["redline_ratio"]:
            tier = "redline"
        elif ratio >= policy["high_ratio"]:
            tier = "high"
        elif ratio >= policy["warning_ratio"]:
            tier = "warning"
        else:
            tier = "normal"
        status = {
            "session": self.session_id,
            "context_window": window,
            "prompt_tokens": tokens or 0,
            "ratio": ratio,
            "pct": None if ratio is None else round(ratio * 100, 1),
            "state": tier,
            "tier": tier,
            "at": _now_ms(),
        }
        _write_json(self.dir / "status.json", status)
        # 老位置留一份，面板和 feiyu-tidy 都在读它
        _write_json(self.root / "data" / "tidy" / "context-status.json", status)
        return status

    # ---------- 核心区 ----------

    def read_core(self) -> dict[str, Any]:
        raw = _read_json(self.core_path, {})
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            entries = []
        clean = []
        for item in entries:
            if isinstance(item, dict) and str(item.get("text") or "").strip():
                clean.append(
                    {
                        "id": str(item.get("id") or f"c{len(clean) + 1:03d}"),
                        "text": str(item["text"]).strip(),
                        "kind": str(item.get("kind") or "note"),
                        "updated_at": item.get("updated_at") or 0,
                    }
                )
        return {
            "version": int(raw.get("version") or 0) if isinstance(raw, dict) else 0,
            "updated_at": (raw.get("updated_at") or 0) if isinstance(raw, dict) else 0,
            "entries": clean,
        }

    def core_prompt(self) -> str:
        """核心区现在挂进系统提示（插件负责），桥接不再前置它。"""
        return ""

    def read_patches(self) -> list[dict[str, Any]]:
        raw = _read_json(self.patches_path, {})
        items = raw.get("items") if isinstance(raw, dict) else None
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def patches_prompt(self) -> str:
        """贴在本轮提示最末尾的那一段修正。它当轮就生效，且不破前缀缓存。

        2026-11-23 主人定：补丁不急并，等「本来就要重算」的时刻再并。
        所以这段可能连着挂很多轮——每轮都贴会一直在历史里堆字，
        改成「有新补丁就贴，否则每三轮贴一次」。
        """
        patches = self.read_patches()
        if not patches:
            return ""
        state = _read_json(self.state_path, {})
        state = state if isinstance(state, dict) else {}
        tick = int(state.get("patch_tick") or 0) + 1
        shown = int(state.get("patch_shown_n") or -1)
        fresh = shown != len(patches)
        state["patch_tick"] = tick
        if not fresh and tick % 3 != 0:
            _write_json(self.state_path, state)
            return ""
        state["patch_shown_n"] = len(patches)
        _write_json(self.state_path, state)
        entries = self.read_core()["entries"]
        by_id = {item["id"]: item for item in entries}
        lines = []
        for patch in patches:
            op = str(patch.get("op") or "")
            target = str(patch.get("target") or "")
            text = str(patch.get("text") or "").strip()
            if op == "add" and text:
                lines.append(f"— 新增：{text}")
            elif op == "replace" and text:
                old = by_id.get(target, {}).get("text", "")
                head = f"（原来写的是「{old[:40]}」）" if old else ""
                lines.append(f"— 更正{head}：{text}")
            elif op == "drop":
                old = by_id.get(target, {}).get("text", "")
                lines.append(f"— 这条不再算数了：「{old[:40]}」")
        if not lines:
            return ""
        return (
            f"（我自己对核心记忆的更正，一共 {len(lines)} 条，比上面那些旧写法新。\n"
            " 这些还没并进核心区，但**已经生效**——不是说没写成。）\n"
            + "\n".join(lines)
            + "）"
        )

    # ---------- 写核心区 ----------

    def snapshot_before_compaction(self, reason: str = "before-compaction") -> dict[str, Any]:
        """压缩前拍一张，落盘原样保留，事后能回看压掉了什么。"""
        try:
            return self.save_snapshot(reason=reason, force=True)
        except Exception as exc:  # noqa: BLE001
            self.log(event="snapshot-failed", error=str(exc))
            return {"saved": False, "error": str(exc)}

    def _write_core(self, entries: list[dict[str, Any]], reason: str, source: str) -> dict[str, Any]:
        before = self.read_core()
        next_version = int(before["version"]) + 1
        payload = {
            "version": next_version,
            "updated_at": _now_ms(),
            "entries": entries[: self.policy()["entries_max"]],
        }
        # 2026-11-23：写之前留一份原件。
        # 今天核心区被清空过两次（一次是我的测试脚本直接删了 core.json），
        # 她第二天说「我写不了核心记忆」——其实是文件没了。有这份就能捞回来。
        if before["entries"]:
            try:
                _write_json(self.core_path.with_suffix(".bak"), before)
            except Exception:
                pass
        _write_json(self.core_path, payload)
        self.log(
            event="core-write",
            reason=reason,
            source=source,
            version=next_version,
            before=[item["text"] for item in before["entries"]],
            after=[item["text"] for item in payload["entries"]],
        )
        return payload

    def heal_core(self) -> dict[str, Any]:
        """核心区被外部清掉了（文件没了、或者版本归零）→ 从备份捞回来。

        什么时候会用到：测试脚本误删、写到一半断电、文件被外部清掉。
        她只看到「核心区 0 条」，然后以为自己写不进去——实际是文件没了。

        注意（2026-11-23 补的逻辑洞）：**她自己把条目全删掉是合法的**，
        那种情况版本号会往前走。所以只在「文件不见了」或「版本号是 0」
        这两种像被外部清掉的情况下才恢复，不能把她主动清空又变回来。
        """
        current = self.read_core()
        if current["entries"]:
            return {"healed": False, "entries": len(current["entries"])}
        if self.core_path.exists() and int(current["version"]) > 0:
            # 文件在、版本也在，只是空的——那是她自己删干净的，尊重它。
            return {"healed": False, "entries": 0, "reason": "emptied-on-purpose"}
        backup = _read_json(self.core_path.with_suffix(".bak"), {})
        entries = backup.get("entries") if isinstance(backup, dict) else None
        if not isinstance(entries, list) or not entries:
            return {"healed": False, "entries": 0}
        payload = {
            "version": int(current["version"]) + 1,
            "updated_at": _now_ms(),
            "entries": entries[: self.policy()["entries_max"]],
        }
        _write_json(self.core_path, payload)
        self.log(event="core-healed", entries=len(payload["entries"]))
        return {"healed": True, "entries": len(payload["entries"])}

    def merge_patches(self, *, reason: str) -> dict[str, Any]:
        patches = self.read_patches()
        if not patches:
            return {"merged": 0}
        core = self.read_core()
        limit = int(self.policy()["entries_max"])
        replaced = sum(1 for patch in patches if patch.get("op") in {"replace", "drop"})
        # 24 小时内换掉超过一半核心区：只报警，不拦（2026-11-22 主人定）。
        # 拦着的后果比放开更糟——补丁会一直挂着，她以为写进去了，实际没有。
        projected = (self.replacements_in_24h() + replaced) / max(1, limit)
        over_half = projected >= float(self.policy()["cumulative_ratio"])
        if over_half:
            self.log(event="merge-half", projected=round(projected, 3))
        entries = [dict(item) for item in core["entries"]]
        index = {item["id"]: position for position, item in enumerate(entries)}
        for patch in patches:
            op = str(patch.get("op") or "")
            target = str(patch.get("target") or "")
            text = local_first_person(str(patch.get("text") or "").strip())
            if op == "add" and text:
                entries.append(
                    {
                        "id": str(patch.get("id") or f"c{len(entries) + 1:03d}"),
                        "text": text,
                        "kind": "note",
                        "updated_at": _now_ms(),
                    }
                )
            elif op == "replace" and text and target in index:
                entries[index[target]]["text"] = text
                entries[index[target]]["updated_at"] = _now_ms()
            elif op == "drop" and target in index:
                entries[index[target]]["dropped"] = True
        entries = [item for item in entries if not item.get("dropped")]
        dropped_for_cap = max(0, len(entries) - limit)
        if dropped_for_cap:
            entries = entries[dropped_for_cap:]
        self._write_core(entries, reason=reason, source="merge")
        _write_json(self.patches_path, {"items": []})
        self._note_replacement(replaced)
        result = {"merged": len(patches), "replaced": replaced, "dropped_for_cap": dropped_for_cap}
        if over_half:
            result["warned"] = "cumulative"
            result["projected"] = projected
        return result

    def _note_replacement(self, count: int) -> None:
        if count <= 0:
            return
        state = _read_json(self.state_path, {})
        state = state if isinstance(state, dict) else {}
        history = [int(value) for value in state.get("replacements", []) if isinstance(value, (int, float))]
        now = _now_ms()
        history.extend([now] * count)
        state["replacements"] = [value for value in history if value >= now - 24 * 3600 * 1000]
        _write_json(self.state_path, state)

    def replacements_in_24h(self) -> int:
        state = _read_json(self.state_path, {})
        state = state if isinstance(state, dict) else {}
        cutoff = _now_ms() - 24 * 3600 * 1000
        return len([value for value in state.get("replacements", []) if int(value) >= cutoff])

    def rewrites_in_24h(self) -> int:
        state = _read_json(self.state_path, {})
        state = state if isinstance(state, dict) else {}
        cutoff = _now_ms() - 24 * 3600 * 1000
        return len([value for value in state.get("rewrites", []) if int(value) >= cutoff])

    def _note_rewrite(self) -> None:
        state = _read_json(self.state_path, {})
        state = state if isinstance(state, dict) else {}
        now = _now_ms()
        history = [int(value) for value in state.get("rewrites", [])]
        history.append(now)
        state["rewrites"] = [value for value in history if value >= now - 24 * 3600 * 1000]
        _write_json(self.state_path, state)

    # ---------- 请求处理 ----------

    def _requests(self) -> list[dict[str, Any]]:
        items = []
        try:
            files = sorted(self.request_dir.glob("*.json"))
        except Exception:
            return []
        for path in files:
            value = _read_json(path, None)
            if isinstance(value, dict):
                value["_path"] = str(path)
                items.append(value)
        return items

    def _drop_request(self, item: dict[str, Any]) -> None:
        try:
            Path(item["_path"]).unlink()
        except Exception:
            pass

    def process_requests(self) -> dict[str, Any]:
        outcome: dict[str, Any] = {"merged": 0, "rewrite": None, "auth": None}
        healed = self.heal_core()
        if healed.get("healed"):
            outcome["healed"] = healed
        patches = self.read_patches()
        requests = self._requests()

        wants_merge = any(item.get("kind") == "merge" for item in requests)
        idle = self._idle_seconds()
        # 「缓存已经凉了」有两种：长时间没说话，或者上一轮本来就大面积没命中。
        # 后一种才是主路——那一轮的钱已经花掉了，这时候并进核心区不额外花钱。
        cold = (idle is not None and idle >= IDLE_MERGE_SECONDS) or self._cache_just_missed()
        # 2026-11-23：补丁不再一等就是几小时。
        # 原来只有「缓存凉了（1 小时没动）」「挂满 10 条」才会并，
        # 结果她写了、`context_read` 还是 0 条，她就以为写不进去。
        # 现在再加两条保底：挂够 4 条就并、最老的一条超过 1 小时就并。
        # 为什么不是 10 分钟：并一次就把系统提示改了，那一轮缓存全废（约 ¥0.15）。
        # 所以并的时机要么是缓存本来就要凉的时候（免费），要么是被这几条保底逼的。
        # 2026-11-23 主人定：只在「本来就要重算」的时刻并，别为了并专门花一次钱。
        # 其余时候就让它们挂在提示末尾（她已经能看到），挂多久都不影响她记不记得。
        # 2026-12-06 修：这两条保底原来只写在注释里，PATCH_MERGE_EAGER /
        # PATCH_MAX_AGE_SECONDS 没有任何引用，正常聊天时她的修订只贴尾巴、
        # core.json 长期不动。现在真正接上：挂满 4 条、或最老一条超过 1 小时就并。
        if patches and (
            wants_merge
            or cold
            or len(patches) >= PATCH_MERGE_EAGER
            or self._oldest_patch_age() >= PATCH_MAX_AGE_SECONDS
        ):
            if wants_merge:
                reason = "merge-request"
            elif cold:
                reason = "cold-cache"
            elif len(patches) >= PATCH_MERGE_EAGER:
                reason = "patch-eager"
            else:
                reason = "patch-age"
            merged = self.merge_patches(reason=reason)
            outcome["merged"] = merged.get("merged", 0)
            if merged.get("warned"):
                outcome["warned"] = merged.get("warned")
                outcome["projected"] = merged.get("projected")

        for item in requests:
            if item.get("kind") == "compact":
                outcome["compact"] = True
                self._drop_request(item)
            elif item.get("kind") == "merge":
                self._drop_request(item)
            elif item.get("kind") == "rewrite":
                result = self.apply_rewrite(item)
                outcome["rewrite"] = result
                if result.get("status") in {"applied", "rejected"}:
                    self._drop_request(item)
                outcome["auth"] = result.get("auth")
        return outcome

    def _cache_just_missed(self) -> bool:
        """上一轮是不是本来就没命中缓存（大面积 miss）。

        如果是，说明那条请求的钱已经付过了——这时候把修订并进核心区，
        等于「顺路」，不会再多花一次。这就是并修订该挑的时刻。
        """
        ledger = self.root / "data" / "wallet.jsonl"
        try:
            lines = ledger.read_text("utf-8").splitlines()
        except Exception:
            return False
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("session") != self.session_id:
                continue
            hit = int(row.get("hit") or 0)
            miss = int(row.get("miss") or 0)
            total = hit + miss
            if total <= 0:
                continue
            return miss >= max(2000, int(total * 0.5))
        return False

    def _oldest_patch_age(self) -> float:
        """最老的那条修订挂了多久（秒）。读不到就当作刚刚挂上。"""
        now = _now_ms()
        oldest = now
        for patch in self.read_patches():
            at = patch.get("at")
            if isinstance(at, (int, float)) and 0 < at < oldest:
                oldest = at
        return max(0.0, (now - oldest) / 1000.0)

    def _idle_seconds(self) -> float | None:
        ledger = self.root / "data" / "wallet.jsonl"
        try:
            lines = ledger.read_text("utf-8").splitlines()
        except Exception:
            return None
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except Exception:
                continue
            # 2026-12-06 修：台账里混着别的会话，不能拿别人的最后一条算「她多久没说话」。
            if row.get("session") != self.session_id:
                continue
            at = row.get("at") or row.get("ts")
            if isinstance(at, (int, float)) and at > 0:
                return max(0.0, time.time() - (at / 1000.0))
        return None

    def diff_ratio(self, current: list[dict[str, Any]], proposed: list[dict[str, Any]]) -> float:
        old = [item["text"].strip() for item in current]
        new = [item["text"].strip() for item in proposed]
        base = max(1, len(old))
        removed = sum(1 for text in old if text not in new)
        return removed / base

    # ---------- 缓存基准 ----------

    def mark_rendered(self) -> None:
        """记下这一轮真正会进系统提示的核心区。

        大修算改动量时拿它当基准，才等于「这一改会让多少已经缓存的内容失效」——
        拿文件里那份比会算虚：文件可能在两次请求之间被合并过，而模型没看见。
        """
        try:
            _write_json(self.rendered_path, {"at": _now_ms(), "entries": self.read_core()["entries"]})
        except Exception:  # noqa: BLE001
            pass

    def baseline_entries(self) -> list[dict[str, Any]]:
        saved = _read_json(self.rendered_path, None)
        if isinstance(saved, dict):
            entries = saved.get("entries")
            if isinstance(entries, list) and entries:
                return entries
        return self.read_core()["entries"]

    def apply_rewrite(self, item: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        policy = self.policy()
        proposed = [entry for entry in item.get("entries", []) if isinstance(entry, dict) and entry.get("text")]
        if not proposed:
            return {"status": "rejected", "reason": "empty"}
        if len(proposed) > int(policy["entries_max"]):
            return {"status": "rejected", "reason": "too-many-entries"}
        if self.rewrites_in_24h() >= int(policy["rewrite_per_24h"]):
            return {"status": "rejected", "reason": "quota"}

        baseline = self.baseline_entries()
        ratio = self.diff_ratio(baseline, proposed)
        used = self.replacements_in_24h()
        cumulative = (used + int(ratio * len(baseline))) / max(1, int(policy["entries_max"]))
        big = ratio >= float(policy["auth_ratio"])

        if not force:
            # 改得多 = 先发口令，主人点头才动。改得少 = 直接换。
            # 24 小时累计超过一半只报警不拦（2026-11-22 主人定）。
            if big:
                auth = self._open_auth(item, ratio)
                return {"status": "pending-auth", "ratio": ratio, "auth": auth}
            if cumulative >= float(policy["cumulative_ratio"]):
                self.log(event="rewrite-half", cumulative=round(cumulative, 3))

        entries = [
            {
                "id": str(entry.get("id") or f"c{position + 1:03d}"),
                "text": local_first_person(str(entry["text"]).strip()),
                "kind": "note",
                "updated_at": _now_ms(),
            }
            for position, entry in enumerate(proposed)
        ]
        self._write_core(entries, reason=str(item.get("reason") or "rewrite"), source="rewrite")
        self._note_rewrite()
        if not big:
            self._note_replacement(int(round(ratio * len(baseline))))
        self.log(event="rewrite-applied", ratio=round(ratio, 3), entries=len(entries))
        return {"status": "applied", "ratio": ratio, "entries": len(entries)}

    # ---------- 授权 ----------

    def _open_auth(self, item: dict[str, Any], ratio: float) -> dict[str, Any]:
        existing = _read_json(self.auth_path, None)
        if isinstance(existing, dict) and existing.get("expires_at", 0) > _now_ms():
            return {"reused": True, "id": existing.get("id"), "expires_at": existing.get("expires_at")}
        auth = {
            "id": str(item.get("id") or f"auth-{_now_ms()}"),
            "created_at": _now_ms(),
            "expires_at": _now_ms() + AUTH_TTL_SECONDS * 1000,
            "ratio": ratio,
            "reason": str(item.get("reason") or ""),
            "entries": item.get("entries") or [],
            "request": item.get("_path"),
        }
        _write_json(self.auth_path, auth)
        self.log(event="auth-requested", ratio=round(ratio, 3), auth=auth["id"])
        return {"reused": False, "id": auth["id"], "expires_at": auth["expires_at"]}

    def pending_auth(self) -> dict[str, Any] | None:
        value = _read_json(self.auth_path, None)
        if not isinstance(value, dict):
            return None
        if value.get("expires_at", 0) <= _now_ms():
            return None
        return value

    def resolve_auth(self, approved: bool) -> dict[str, Any]:
        auth = self.pending_auth()
        if not auth:
            return {"ok": False, "reason": "no-pending"}
        try:
            self.auth_path.unlink()
        except Exception:
            pass
        if not approved:
            self.log(event="auth-denied", auth=auth.get("id"))
            return {"ok": True, "approved": False}
        result = self.apply_rewrite(
            {"entries": auth.get("entries") or [], "reason": auth.get("reason") or ""},
            force=True,
        )
        self.log(event="auth-approved", auth=auth.get("id"), status=result.get("status"))
        return {"ok": True, "approved": True, "result": result}

    # ---------- 快照 ----------

    def _snapshot_payload(self, status: dict[str, Any], reason: str) -> dict[str, Any]:
        core = self.read_core()
        patches = self.read_patches()
        session_meta = None
        if self.session_file is not None and self.session_file.exists():
            try:
                stat = self.session_file.stat()
                session_meta = {
                    "path": str(self.session_file),
                    "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime * 1000),
                }
            except Exception:
                session_meta = None
        # 2026-11-24 主人定：快照别太大、格式整齐。
        # 只留「事后回看压掉了什么」真正用得上的：谁、什么时候、占多少、核心区、修订、最近几轮。
        turns = self._recent_turns()
        payload = {
            "version": 2,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z"),
            "reason": reason,
            "status": {
                "session": status.get("session"),
                "context_window": status.get("context_window"),
                "prompt_tokens": status.get("prompt_tokens"),
                "ratio": status.get("ratio"),
                "pct": status.get("pct"),
            },
            "core": {
                "version": core.get("version"),
                "entries": [item.get("text") for item in core.get("entries", [])],
            },
            "patches": [
                {key: patch.get(key) for key in ("op", "target", "text")} for patch in patches
            ],
            "turns": [
                {
                    "at": row.get("at"),
                    "prompt_chars": row.get("prompt_chars"),
                    "reply_chars": row.get("reply_chars"),
                    "prompt": str(row.get("prompt") or "")[:200],
                    "reply": str(row.get("reply") or "")[:200],
                }
                for row in turns[-8:]
            ],
            "session_file": session_meta,
        }
        return payload

    def _recent_turns(self) -> list[dict[str, Any]]:
        try:
            lines = self.live_turn_file.read_text("utf-8").splitlines()
        except Exception:
            return []
        rows = []
        for line in lines[-64:]:
            try:
                value = json.loads(line)
            except Exception:
                continue
            if value.get("session") == self.session_id:
                rows.append(value)
        return rows[-24:]

    # 75% 以上、她还没按压缩的时候，每隔这么久留一张证据
    WATCH_SNAPSHOT_GAP = 900.0

    def snapshot_watch(self, status: dict[str, Any]) -> dict[str, Any]:
        """过了 75% 又迟迟不压：隔一刻钟拍一张，别让它一张都没有。

        为什么要拍：这个区间是「迟早要压、但还没压」的危险段。真出事时
        手里得有一张「压之前长什么样」的照片，而不是只有压缩那一刻的。
        """
        try:
            ratio = float(status.get("ratio") or 0.0)
        except Exception:  # noqa: BLE001
            return {"saved": False}
        if ratio < self.MUST_COMPACT_AT:
            return {"saved": False, "reason": "below-watch-line"}
        now = time.time()
        if now - float(getattr(self, "_last_watch_at", 0.0) or 0.0) < self.WATCH_SNAPSHOT_GAP:
            return {"saved": False, "reason": "watch-interval"}
        self._last_watch_at = now
        return self.save_snapshot(reason="pre-compaction-watch", force=True)

    def save_snapshot(self, *, reason: str, force: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force and now - self._last_snapshot_at < SNAPSHOT_MIN_INTERVAL:
            return {"saved": False, "reason": "interval"}
        self._last_snapshot_at = now
        payload = self._snapshot_payload(self.status(), reason)
        name = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{int(now * 1000) % 1000:03d}.json"
        path = self.snapshot_dir / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        # 不压缩：原样落地，事后再读就是当时的样子
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1), "utf-8")
        temporary.replace(path)
        thinned = self.thin_snapshots()
        return {
            "saved": True,
            "path": str(path),
            "bytes": path.stat().st_size,
            "reason": reason,
            "thinned": thinned,
        }

    def _snapshot_files(self) -> list[tuple[float, Path]]:
        items = []
        try:
            for path in self.snapshot_dir.glob("*.json"):
                try:
                    items.append((path.stat().st_mtime, path))
                except Exception:
                    continue
        except Exception:
            return []
        items.sort()
        return items

    def thin_snapshots(self) -> dict[str, Any]:
        """按指数阶梯稀释：越往前越稀，但最老的那一份永远留着。"""
        items = self._snapshot_files()
        if not items:
            return {"kept": 0, "removed": 0}
        now = time.time()
        keep: list[Path] = []
        last_kept_at: dict[int, float] = {}
        for mtime, path in reversed(items):
            age = now - mtime
            step = SNAPSHOT_LADDER[-1][1]
            for limit, interval in SNAPSHOT_LADDER:
                if age <= limit:
                    step = interval
                    break
            bucket = int(step)
            previous = last_kept_at.get(bucket)
            if previous is None or (previous - mtime) >= step:
                keep.append(path)
                last_kept_at[bucket] = mtime
        keep.append(items[0][1])  # 最老的永远在
        keep = list(dict.fromkeys(keep))

        removed = 0
        for _mtime, path in items:
            if path not in keep:
                try:
                    path.unlink()
                    removed += 1
                except Exception:
                    pass

        total = sum(path.stat().st_size for _mtime, path in self._snapshot_files())
        while total > SNAPSHOT_BUDGET_BYTES:
            # 2026-12-06 修：keep 是从新到旧排的，candidates[0] 是刚拍的那张。
            # 超预算时只从中间/偏老的那一段拿，连新拍的和最老的档案都保住；
            # 只剩两张时就不删了（两张不可能撑爆 50MB），别为了省字节把刚拍的删掉。
            candidates = [
                path for path in keep
                if path not in (keep[0], keep[-1]) and path.exists()
            ]
            if not candidates:
                break
            victim = candidates[-1]
            try:
                size = victim.stat().st_size
                victim.unlink()
                keep.remove(victim)
                total -= size
                removed += 1
            except Exception:
                break
        return {"kept": len(keep), "removed": removed, "bytes": total}

    # ---------- 主入口 ----------

    def prepare(self, *, reason: str = "turn") -> dict[str, Any]:
        status = self.status()
        outcome = self.process_requests()
        patches_text = self.patches_prompt()
        hint, notify = self._tier_messages(status)
        if notify is None and outcome.get("warned") == "cumulative":
            notify = self._blocked_notice(outcome)

        # 2026-11-24 主人定：平时不拍。只在两种时候留证据——
        #   1. 真压之前（桥接那边调 snapshot_before_compaction，强制拍）
        #   2. 过了 75% 又迟迟不压，隔一刻钟拍一张（snapshot_watch）
        snapshot = self.snapshot_watch(status)
        pending = self.pending_auth()
        saved = _read_json(self.state_path, {})
        saved = saved if isinstance(saved, dict) else {}
        saved["parked"] = False
        saved["pending_auth"] = 1 if pending else 0
        _write_json(self.state_path, saved)
        # 这一轮真正会进系统提示的核心区，记下来当大修的比对基准
        self.mark_rendered()

        return {
            "status": status,
            "snapshot": snapshot,
            "core": self.core_prompt(),
            "patches": patches_text,
            "hint": hint,
            "notify": notify,
            "park": False,
            "tier": status["state"],
            "outcome": outcome,
            "pending_auth": pending,
        }

    # ---------- 压缩前的提醒 ----------
    #
    # 2026-11-24 主人定：不靠 DSH 自己判断（它的计量器按「4 字符 = 1 token」算，
    # 中文被它算成三分之一，压力压缩对她永远不会触发，只会在撞墙后被逼着压）。
    # 所以改成**我们全程主动管**：
    #
    #   65%  开始提醒她写中期记忆
    #   68%  语气加重，频率加快
    #   71%  更急
    #   75%  强提醒她按压缩（快照也从这条线开始拍）
    #   90%  我们自己按压缩（见 auto_compact_due）
    #
    # 这些百分比全部按**账单上的真实 token / 窗口**算，不是估计值。

    # 从多少开始提醒
    MIDTERM_HINT_FROM = 0.65
    # 分档：达到哪一档、提醒间隔多久、话怎么说
    MIDTERM_TIERS: tuple[tuple[float, float, str], ...] = (
        (
            0.75,
            120.0,
            "（上下文 {pct}% 了，**必须压缩了**。"
            "先用 notebook_read 把记事本翻出来看一遍，把重要的合并进中期记忆（midterm_write），"
            "然后调 context_compact。到 90% 我会自己压，不等你。）",
        ),
        (
            0.71,
            120.0,
            "（上下文已经 {pct}% 了，很快就到 75% 那条线。"
            "马上用 midterm_write 把这段的来龙去脉写下来——"
            "压完被切掉的部分就靠它接上。）",
        ),
        (
            0.68,
            300.0,
            "（上下文 {pct}% 了。先停一下手头的事，用 midterm_write 把这段写进中期记忆："
            "在聊什么、聊到哪、答应过什么、还欠什么。到了 90% 我就自己压了。）",
        ),
        (
            0.65,
            600.0,
            "（上下文 {pct}% 了。有空的话先把中期记忆更新一下（midterm_write），"
            "到 90% 我会自己压一次。）",
        ),
    )
    # 75%：强提醒「必须压了」，动作还是她按（她说写完中期记忆再压）
    # 90%：**系统强制压**，不等她；压完之后这一轮照常，但要立刻压下去
    AUTO_COMPACT_AT = 0.90
    MUST_COMPACT_AT = 0.75

    def _midterm_hint(self, status: dict[str, Any]) -> str:
        ratio = float(status.get("ratio") or 0.0)
        if ratio < self.MIDTERM_HINT_FROM:
            return ""
        pct = status.get("pct")
        if pct is None:
            pct = round(ratio * 100)
        saved = _read_json(self.state_path, {})
        saved = saved if isinstance(saved, dict) else {}
        now = time.time()
        last = float(saved.get("midterm_hinted_at") or 0)
        for floor, gap, template in self.MIDTERM_TIERS:
            if ratio >= floor:
                if now - last < gap:
                    return ""
                saved["midterm_hinted_at"] = now
                _write_json(self.state_path, saved)
                self.log(event="midterm-hint", pct=pct, tier=floor)
                return template.format(pct=pct)
        return ""

    def auto_compact_due(self, status: dict[str, Any] | None = None) -> bool:
        """到 90% 了没有。到了就该由我们自己按一次压缩，别等 DSH 撞墙。"""
        info = status or self.status()
        try:
            return float(info.get("ratio") or 0.0) >= self.AUTO_COMPACT_AT
        except Exception:  # noqa: BLE001
            return False

    def _blocked_notice(self, outcome: dict[str, Any]) -> dict[str, Any] | None:
        """24 小时换掉一半核心区：只告诉你一声，不拦（2026-11-22 主人定）。"""
        saved = _read_json(self.state_path, {})
        saved = saved if isinstance(saved, dict) else {}
        now = time.time()
        if now - float(saved.get("blocked_notified_at") or 0) < 7200:
            return None
        saved["blocked_notified_at"] = now
        _write_json(self.state_path, saved)
        projected = outcome.get("projected")
        share = f"（约 {round(float(projected) * 100)}%）" if isinstance(projected, (int, float)) else ""
        self.log(event="half-notified", projected=projected)
        return {
            "kind": "half",
            "text": (
                f"她 24 小时内换掉的核心记忆超过一半了{share}。\n"
                "我没拦，这条只是告诉你一声。"
            ),
        }

    def _tier_messages(self, status: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """只做两件事：快压缩时提醒她写中期记忆；别的预警全撤了。

        2026-11-23 主人定：70/80/90 三级预警取消，不管那么多。
        留下来的只有：
          · 核心区超限（在 context_patch 那边拒绝）
          · 24 小时换掉一半核心区（_blocked_notice，只通知不拦）
          · 快压缩了（这里）
        """
        return self._midterm_hint(status), None

    # ---------- 日志 ----------

    def log(self, **fields: Any) -> None:
        record = {"at": _now_ms(), "iso": datetime.now(timezone.utc).isoformat()}
        record.update(fields)
        try:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass