"""Every page shows the Budfinder badge as its icon, never the old personal one."""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import build_static_pages as pages

BADGE = "images/budfinder-badge-v3.ico"
OLD_ICONS = ("IMG_5124", "budfinder-mark-v2.ico")


def icon_links(html: str):
    return re.findall(r'<link[^>]*rel="(?:shortcut )?icon"[^>]*href="([^"]+)"', html)


class SiteIconTests(unittest.TestCase):
    def test_every_root_page_links_the_badge(self):
        for page in sorted(ROOT.glob("*.html")):
            html = page.read_text(encoding="utf-8")
            with self.subTest(page=page.name):
                self.assertEqual([link.lstrip("/") for link in icon_links(html)], [BADGE])
                for old in OLD_ICONS:
                    self.assertNotIn(old, html)

    def test_generated_pages_link_the_badge(self):
        html = pages.page(path="/x/", title="x", description="x", crumbs=[("Home", "/")], body="", dataset=None)
        self.assertEqual(icon_links(html), ["/" + BADGE])

    def test_the_old_personal_icon_is_not_published(self):
        self.assertFalse((ROOT / "images" / "IMG_5124.ico").exists())

    def test_default_addresses_serve_the_badge_too(self):
        # Browsers, bookmark tools and iPhones ask for these without a link tag.
        for name in ("favicon.ico", "apple-touch-icon.png"):
            self.assertTrue((ROOT / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
