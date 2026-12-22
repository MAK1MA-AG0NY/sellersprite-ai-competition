"""售后客服页签整合的静态回归：不启动浏览器、不访问网络。

动态交互（切页、筛选、复制、生成）另用 Playwright 对 8765 实测。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web_index.html").read_text(encoding="utf-8")


class AftercareIntegrationTests(unittest.TestCase):
    def test_nav_tab_and_panel_registered(self):
        self.assertIn('id="amzTabAftercare"', HTML)
        self.assertIn('href="#aftercare"', HTML)
        self.assertIn('aria-controls="amzPanelAftercare"', HTML)
        self.assertIn('id="amzPanelAftercare"', HTML)
        self.assertIn("'#aftercare': ['amzTabAftercare', '售后客服']", HTML)

    def test_aftercare_assets_linked(self):
        self.assertIn('href="/aftercare-ui/panel.css"', HTML)
        self.assertIn('src="/aftercare-ui/panel.js"', HTML)
        web = ROOT / "aftercare" / "web"
        self.assertTrue((web / "panel.css").is_file())
        self.assertTrue((web / "panel.js").is_file())

    def test_panel_scripts_use_the_bridge_api_only(self):
        js = (ROOT / "aftercare" / "web" / "panel.js").read_text(encoding="utf-8")
        calls = re.findall(r'api\((["`])(/api/[^"`]+)', js)
        self.assertTrue(calls)
        self.assertTrue(all(path.startswith("/api/aftercare/") for _, path in calls), calls[:3])

    def test_html_ids_are_unique(self):
        ids = re.findall(r'\bid="([^"]+)"', HTML)
        self.assertEqual(len(ids), len(set(ids)), [i for i in ids if ids.count(i) > 1][:5])

    def test_panel_sections_are_separate_views(self):
        for vid in ("ac-view-overview", "ac-view-drafts", "ac-view-settings"):
            self.assertEqual(HTML.count('id="' + vid + '"'), 1, vid)
        js = (ROOT / "aftercare" / "web" / "panel.js").read_text(encoding="utf-8")
        self.assertIn("window.aftercareOnShow = aftercareOnShow", js)


if __name__ == "__main__":
    unittest.main()
