"""把 wechatauto 的「拟人节奏」调成适合常驻聊天的一档。

背景（2026-11-20 主人报的「字打在对话框里半天不发」）：
  wechatauto 有一层防风控的拟人节流，默认档 natural 的规矩是
  「120 秒内最多对外写 6 次，超了就冷却 30~75 秒」。她正常聊天时一分钟能回好几个
  人，很容易撞上限，于是表现成：字已经打进输入框了，就是迟迟不回车。

  节流本身要留着（2026-09-21 这个号被风控过一次，重新登录），但档位不该是
  「一聊天就撞墙」。这里换成：两次写动作之间 0.8~2 秒、120 秒内最多 12 次、
  撞上限冷却 3~8 秒。仍然不是固定节奏，最坏也只等 8 秒。

谁调用：搬运工启动时（wechat_helper_server.Worker._refresh），在 import wechat_io 之前。
"""

from __future__ import annotations

# 目标值：够自然，但不会让一句回话在输入框里放半分钟
GAP = (0.8, 2.0)
BURST = 12
COOLOFF = (3.0, 8.0)


def apply() -> dict:
    """调档；wechatauto 不在就当没事（比如测试环境）。返回实际生效的参数。"""
    try:
        from wechatauto import rhythm  # noqa: PLC0415

        rhythm.set_profile("fast")
        tuned = rhythm.configure(gap=GAP, burst=BURST, cooloff=COOLOFF, window=120.0)
        return {"ok": True, "gap": tuned.gap, "burst": tuned.burst, "cooloff": tuned.cooloff}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}