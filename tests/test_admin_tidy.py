"""Admin home to-do list, menu queue ages, publishing and protection from other websites."""
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import coffeeshop_menu_app as admin
except ModuleNotFoundError as exc:
    if exc.name == "flask":
        raise unittest.SkipTest("Admin tests require Flask.") from exc
    raise


class AdminTidyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "fixture.sqlite")
        c = admin.db_connect(self.db)
        admin.db_init(c)
        today = date.today()
        menus = [(1, "Old Shop", "processed", (today - timedelta(days=500)).isoformat()),
                 (2, "New Shop", "new", (today - timedelta(days=3)).isoformat()),
                 (3, "Fresh Shop", "processed", (today - timedelta(days=20)).isoformat()),
                 (4, "Broken Shop", "error", None)]
        for shop_id, name, status, posted in menus:
            c.execute("INSERT INTO shops(id,name,city,shop_url,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                      (shop_id, name, "Utrecht", "", "2026-01-01", "2026-01-01"))
            c.execute("INSERT INTO menus(shop_id,fetched_at_utc,source_page_url,image_url,local_path,sha256,bytes,"
                      "status,source_menu_date) VALUES(?,?,?,?,?,?,?,?,?)",
                      (shop_id, "2026-11-20T16:38:12.881147+00:00", "", "", "", "", 0, status, posted or ""))
        c.commit()
        c.close()
        app = admin.create_app(self.db, "fixture.csv", self.tmp.name, json_export_dir=self.tmp.name)
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_queue_lists_what_needs_attention_with_readable_dates_and_ages(self):
        page = self.client.get("/queue").get_data(as_text=True)
        self.assertIn("Needs attention (3)", page)
        self.assertIn("All menus (4)", page)
        for shown in ("New Shop", "Broken Shop", "Old Shop", "over a year old", "16 months", "20 Nov 2026"):
            self.assertIn(shown, page)
        self.assertNotIn("Fresh Shop", page, "up-to-date menus are hidden by default")
        self.assertNotIn("2026-11-20T16:38", page, "no raw timestamps")
        self.assertLess(page.index("New Shop"), page.index("Broken Shop"))
        self.assertLess(page.index("Broken Shop"), page.index("Old Shop"))
        self.assertIn("Fresh Shop", self.client.get("/queue?view=all").get_data(as_text=True))

    def test_home_is_a_to_do_list_with_counts(self):
        page = self.client.get("/").get_data(as_text=True)
        for label in ("To do", "New menus to enter", "Menus over a year old", "Scraper errors",
                      "Website changes not yet published", "3 · Publish to budfinder.org", "Technical details"):
            self.assertIn(label, page)
        row = page[page.index("Menus over a year old") - 200:page.index("Menus over a year old")]
        self.assertIn(">1<", row.replace(" ", ""))

    def test_other_websites_cannot_change_anything(self):
        evil = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}
        self.assertEqual(self.client.post("/export_json", headers=evil).status_code, 403)
        self.assertEqual(self.client.post("/publish", headers={"Origin": "null"}).status_code, 403)
        finish = self.client.get("/shop/1/finish?allow_empty=1", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(finish.status_code, 403, "a hidden image on another site cannot finish a menu")
        self.assertEqual(self.client.get("/queue", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 200,
                         "reading pages is unaffected")
        with patch.object(admin, "start_publish", return_value=True) as start:
            own = self.client.post("/publish", headers={"Origin": "http://localhost",
                                                        "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(own.status_code, 302, "the admin's own buttons still work")
        start.assert_called_once()

    def test_publish_status_counts_changed_files_without_uploading(self):
        release_dir = Path(self.tmp.name, "database")
        release_dir.mkdir()
        (release_dir / "release.json").write_text('{"files": {"a.html": "new", "b.html": "same"}}')
        upload_site = admin._upload_site_module(admin.os.path.dirname(admin.__file__))
        with patch.object(upload_site, "read_live_release", return_value={"a.html": "old", "b.html": "same",
                                                                            "strains/x/index.html": "gone"}):
            status = admin.publish_status(self.tmp.name)
        self.assertEqual((status["changes"], status["deletions"], status["up_to_date"]), (1, 1, False))
        self.assertFalse(status["running"])


class DateHelperTests(unittest.TestCase):
    def test_readable_dates_and_ages(self):
        self.assertEqual(admin.nice_date("2026-10-14T09:22:10.295429+00:00"), "14 Oct 2026")
        self.assertEqual(admin.nice_date(None), "Unknown")
        self.assertEqual([admin.menu_age(d) for d in (1, 10, 30, 400, 900, None)],
                         ["1 day", "10 days", "4 weeks", "13 months", "2 years", "–"])


if __name__ == "__main__":
    unittest.main()
