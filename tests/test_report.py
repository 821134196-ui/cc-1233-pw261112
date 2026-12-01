"""报告层测试：控制台宽度工具、HTML/SVG 产物良构、run_experiment 全门禁。"""

import json
import os
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.experiment import run_experiment
from cluster_sim.report import _dw, _ljust_dw, _rjust_dw


class WidthHelperTest(unittest.TestCase):
    def test_cjk_width(self):
        self.assertEqual(_dw("指标"), 4)
        self.assertEqual(_dw("vol-orphan-o"), 12)
        self.assertEqual(_dw("回执/列表"), 9)  # 4 个全角字=8 + '/'=1

    def test_pad_keeps_display_width(self):
        s = _ljust_dw("指标", 10)
        self.assertEqual(_dw(s), 10)
        self.assertEqual(s[0:2], "指标")
        s2 = _rjust_dw("391", 10)
        self.assertEqual(_dw(s2), 10)
        self.assertTrue(s2.endswith("391"))


class ExperimentArtifactsTest(unittest.TestCase):
    def test_run_experiment_writes_all_artifacts_and_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = run_experiment(seed=20261202, out_dir=tmp,
                                include_negative=True, write_html=True)
            self.assertEqual(rc, 0)
            for name in ("recovery_report.json", "recovery_report.md",
                         "recovery_timeline.html"):
                path = os.path.join(tmp, name)
                self.assertTrue(os.path.isfile(path), name)
                self.assertGreater(os.path.getsize(path), 1000, name)

            html_path = os.path.join(tmp, "recovery_timeline.html")
            with open(html_path, encoding="utf-8") as fh:
                html = fh.read()
            # 自包含：无外部 http 资源引用
            self.assertNotIn('src="http', html)
            self.assertNotIn('href="http', html)
            # 图表两片内联 SVG（柱状 + 甘特）+ 横幅状态图标，均为良构 XML
            svgs = re.findall(r"<svg\b.*?</svg>", html, flags=re.S)
            self.assertEqual(len(svgs), 3)
            for i, s in enumerate(svgs):
                try:
                    ET.fromstring(s)
                except ET.ParseError as exc:  # pragma: no cover
                    self.fail(f"svg#{i} not well-formed: {exc}")
            # 关键结论数字进入 HTML
            for token in ("196", "391", "2.0", "node-e", "vol-orphan-o",
                          "全局核对后领养", "逐节点领养"):
                self.assertIn(token, html, token)
            # 明暗主题样式都在
            self.assertIn("prefers-color-scheme: dark", html)
            self.assertIn('data-theme="dark"', html)

            import json as _json
            with open(os.path.join(tmp, "recovery_report.json"), encoding="utf-8") as fh:
                payload = _json.load(fh)
            self.assertTrue(payload["headline"]["verdict"]["passed"])
            self.assertEqual(payload["comparison"]["global"]["recovery_time_ms"], 196)
            self.assertEqual(payload["comparison"]["per_node"]["recovery_time_ms"], 391)

    def test_run_without_negative_and_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = run_experiment(out_dir=tmp, include_negative=False, write_html=False)
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.exists(os.path.join(tmp, "recovery_timeline.html")))
            with open(os.path.join(tmp, "recovery_report.json"), encoding="utf-8") as fh:
                payload = json.load(fh)
            self.assertIn("per_node", payload["comparison"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
