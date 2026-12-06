"""发布前冒烟：路径可移植、状态文案、人设模板、审计。

不碰网络、不碰微信、不读写用户的运行数据；CI 里就是跑这几条。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "FeiyuProject"))


class Smoke(unittest.TestCase):
    def test_home_is_portable(self) -> None:
        """仓库放哪，「家」就在哪——不绑盘符、不绑用户名。"""
        from feiyu.home import HOME, PROJECT

        self.assertEqual(HOME, ROOT)
        self.assertEqual(PROJECT, ROOT / "FeiyuProject")

    def test_status_text_has_no_leftovers(self) -> None:
        from feiyu import status_text as st

        for pct in (12, 61, 82, 95, None):
            line = st.context_line(pct, "有点乏", "紧")
            self.assertTrue(line.startswith("（") and line.endswith("）"))
            self.assertNotIn("{", line)
            self.assertNotIn("}", line)
            self.assertNotIn("你", line)

    def test_persona_template_parses(self) -> None:
        data = json.loads((ROOT / "serene" / "personas" / "yu.json").read_text("utf-8"))
        self.assertTrue(str(data.get("name") or "").strip())
        self.assertIsInstance(data.get("summary"), str)

    def test_no_personal_ids_in_source(self) -> None:
        """审计脚本的第二道保险：源码里不许出现真实微信号。"""
        import re

        pattern = re.compile(r"wxid_[A-Za-z0-9]{6,}")
        hits = []
        for path in (ROOT / "FeiyuProject").rglob("*"):
            if path.suffix.lower() not in {".py", ".js", ".mjs", ".md", ".json", ".ps1", ".cmd"}:
                continue
            if "node_modules" in path.parts:
                continue
            try:
                text = path.read_text("utf-8")
            except UnicodeDecodeError:
                continue
            if pattern.search(text):
                hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(hits, [])

    def test_release_audit_passes(self) -> None:
        sys.path.insert(0, str(ROOT / "tools"))
        from release_audit import audit

        audit(ROOT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
