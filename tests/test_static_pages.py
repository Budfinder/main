"""Generated shop and strain pages show menu dates, addresses, hours and old menus."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_static_pages as pages
import check_release


def listing(shop_id, name, price, menu_date, old=0):
    return {"shop_id": shop_id, "shop_key": f"cs-{shop_id}", "shop_name": name, "shop_city": "Utrecht",
            "strain_id": 1, "strain_name": "Same Strain", "strain_name_normalised": "same strain",
            "base_type": "hybrid", "price_amount": price, "price_currency": "€", "price_unit": "g",
            "package_weight_g": 1, "price_check": "", "old_menu": old, "source_menu_date": menu_date}


class StaticPageTests(unittest.TestCase):
    def build(self, hours=None):
        root = Path(self.directory.name)
        db = root / "database"
        db.mkdir()
        shops = [
            {"shop_id": 1, "shop_key": "cs-1", "name": "New Shop", "city": "Utrecht", "shop_url": "https://x/1",
             "show_in_admin": 1, "is_closed": 0, "menu_status": "processed", "address": "New Shop, Street 1, Utrecht",
             "source_menu_date": "2026-10-01"},
            {"shop_id": 2, "shop_key": "cs-2", "name": "Old Shop", "city": "Utrecht", "shop_url": "https://x/2",
             "show_in_admin": 1, "is_closed": 0, "menu_status": "processed", "address": "Street 2, Utrecht",
             "source_menu_date": "2016-01-28"},
        ]
        offerings = [listing(1, "New Shop", 10, "2026-10-01"), listing(2, "Old Shop", 6, "2016-01-28", old=1)]
        (db / "shops.json").write_text(json.dumps(shops))
        (db / "active_offerings.json").write_text(json.dumps(offerings))
        snapshot = "2026-11-18T09:00:00+00:00"
        (db / "home_summary.json").write_text(json.dumps({
            "exported_at_utc": snapshot, "network": {"active_shops": 2, "active_listings": 2}
        }))
        (db / "manifest.json").write_text(json.dumps({"exported_at_utc": snapshot}))
        if hours:
            (db / "opening_hours.json").write_text(json.dumps(hours))
        pages.build(root)
        return root

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.directory.cleanup()

    def read(self, root, path):
        return (root / path / "index.html").read_text(encoding="utf-8")

    def test_release_detects_a_partial_upload_and_rebuilds_consistently(self):
        root = self.build()
        self.assertEqual(check_release.verify(root), [])
        self.assertEqual((root / "database" / "release.json").stat().st_mode & 0o777, 0o644,
                         "the web server must be able to read the release list once uploaded")
        directory = root / "coffeeshops" / "index.html"
        directory.write_text(directory.read_text() + "stale page")
        self.assertTrue(any("coffeeshops/index.html" in error for error in check_release.verify(root)))
        pages.build(root)
        self.assertEqual(check_release.verify(root), [])

    def test_city_strain_links_keep_the_city_in_the_comparison(self):
        root = self.build()
        city = self.read(root, "coffeeshops/utrecht")
        self.assertIn("detail=strain&amp;strain=Same+Strain&amp;filter_city=Utrecht", city)
        self.assertIn("compare in Utrecht", city)

    def test_old_menu_is_shown_with_its_date_but_not_compared(self):
        root = self.build()
        old = self.read(root, "coffeeshops/utrecht/old-shop")
        self.assertIn("Menu dated 28 January 2016", old)
        self.assertIn("over a year old", old)
        self.assertIn("from €6/g", old, "the shop's own page still shows its own prices")
        self.assertIn("Street 2, Utrecht", old)
        new = self.read(root, "coffeeshops/utrecht/new-shop")
        self.assertIn("Street 1, Utrecht", new)
        self.assertNotIn("New Shop, Street 1", new, "the shop name is not repeated in the address")
        self.assertNotIn("over a year old", new)
        strain = self.read(root, "strains/same-strain")
        self.assertIn("Old menu", strain)
        self.assertNotIn("from €6/g", strain, "the old €6 menu never becomes the lowest price")

    def test_opening_hours_appear_with_source_and_warning(self):
        hours = {"fetched_at_utc": "2026-11-18T10:00:00+00:00", "shops": {"1": {
            "info_url": "https://www.coffeeshopdirect.com/new.html", "summary": "Mon-Sun 10:00-23:00",
            "checked_at_utc": "2026-11-18T10:00:00+00:00",
            "days": [{"day": "Monday", "hours": "10:00–23:00"}, {"day": "Sunday", "hours": "Closed"}]}}}
        root = self.build(hours)
        new = self.read(root, "coffeeshops/utrecht/new-shop")
        self.assertIn("Opening hours", new)
        self.assertIn("<th scope=\"row\">Monday</th><td>10:00–23:00</td>", new)
        self.assertIn("checked 18 November 2026. Hours change, so check before you go.", new)
        self.assertIn("https://www.coffeeshopdirect.com/new.html", new)
        self.assertNotIn("Opening hours", self.read(root, "coffeeshops/utrecht/old-shop"))

    def test_a_full_week_collapses_and_shows_open_now(self):
        days = [{"day": day, "hours": "07:00–01:00"} for day in pages.DAYS]
        root = self.build({"shops": {"1": {"days": days, "checked_at_utc": "2026-11-18T10:00:00+00:00"}}})
        new = self.read(root, "coffeeshops/utrecht/new-shop")
        self.assertIn('<th scope="row">Daily</th><td>07:00–01:00</td>', new)
        self.assertNotIn(">Monday<", new, "seven identical rows become one")
        self.assertIn('class="open-status" data-hours=', new)
        self.assertIn(pages.HOURS_SCRIPT, new, "the page loads the small open-now script")
        city = self.read(root, "coffeeshops/utrecht")
        self.assertIn("data-hours-short", city, "the city list shows open now under each shop")
        self.assertNotIn(pages.HOURS_SCRIPT, self.read(root, "strains/same-strain"), "strain pages need no script")

    def test_every_root_page_is_in_the_release(self):
        root = Path(self.directory.name)
        (root / "skunkworks.html").write_text("<!doctype html><title>Skunkworks</title>", encoding="utf-8")
        self.build()
        files = json.loads((root / "database" / "release.json").read_text())["files"]
        self.assertIn("skunkworks.html", files, "a page added to the site root is uploaded too")

    def test_source_images_no_page_uses_stay_off_the_server(self):
        root = Path(self.directory.name)
        (root / "images" / "logos").mkdir(parents=True)
        for name in ("hero.png", "hero-640.webp", "drawn-in.png", "logos/some-shop.png"):
            (root / "images" / name).write_bytes(b"image")
        (root / "images" / "map.svg").write_text('<svg><image href="drawn-in.png"/></svg>', encoding="utf-8")
        (root / "index.html").write_text('<img src="images/hero-640.webp"><img src="images/map.svg">',
                                         encoding="utf-8")
        self.build()
        release = root / "database" / "release.json"
        older = json.loads(release.read_text())
        older["files"]["images/hero.png"] = "sent before this rule"
        release.write_text(json.dumps(older))
        pages.build(root)  # the previous release list names hero.png, which must not count as a use
        files = json.loads((root / "database" / "release.json").read_text())["files"]
        self.assertNotIn("images/hero.png", files, "the full-size source of a .webp is not uploaded")
        for kept in ("images/hero-640.webp", "images/map.svg", "images/drawn-in.png", "images/logos/some-shop.png"):
            self.assertIn(kept, files, f"{kept} is used (or named by code), so it is uploaded")
        self.assertEqual(check_release.verify(root), [])

    def test_index_maps_city_prices_and_ranks_them(self):
        root = self.build()
        index = (root / "coffeeshops" / "index.html").read_text(encoding="utf-8")
        self.assertIn('class="bars"', index)
        self.assertIn("/images/key-figures/euro-price-tag.png", index)
        self.assertIn("Typical price by city", index)
        self.assertEqual(pages.price_band(9, 10), "below")
        self.assertEqual(pages.price_band(10.2, 10), "about")
        self.assertEqual(pages.price_band(11, 10), "above")
        x, y = pages.map_xy(52.37, 4.9)  # Amsterdam sits west of centre on the 1200 x 1400 map
        self.assertTrue(450 < x < 550 and 560 < y < 660, (x, y))

    def test_shop_pages_list_paths_for_the_map_and_search(self):
        root = self.build()
        listing = json.loads((root / "database" / pages.SHOP_PAGES_FILE).read_text())
        self.assertEqual(listing["shops"]["1"], "/coffeeshops/utrecht/new-shop/")
        self.assertEqual(listing["cities"]["utrecht"], "/coffeeshops/utrecht/")
        self.assertNotIn("utrecht", listing["points"], "no point without shop coordinates")
        city = {"shops": [{"lat": "52.09", "lng": "5.12"}, {"lat": "52.11", "lng": "5.10"}, {"lat": "", "lng": ""}]}
        self.assertEqual(pages.city_point(city), [52.1, 5.11], "the middle of the city's coffeeshops")
        self.assertIn("database/shop_pages.json", json.loads((root / "database" / "release.json").read_text())["files"])


class CaliAndNamesTests(unittest.TestCase):
    """Cali listings are compared with Cali only, and ALL-CAPS names are softened."""

    def test_cali_has_its_own_typical_price(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "database"
            db.mkdir()
            shops = [{"shop_id": i, "shop_key": f"cs-{i}", "name": f"Shop {i}", "city": "Utrecht", "shop_url": "",
                      "show_in_admin": 1, "is_closed": 0, "menu_status": "processed", "address": "",
                      "source_menu_date": "2026-10-01"} for i in (1, 2, 3, 4)]
            rows = [listing(1, "Shop 1", 10, "2026-10-01"), listing(2, "Shop 2", 12, "2026-10-01"),
                    dict(listing(3, "Shop 3", 20, "2026-10-01"), is_cali=1), dict(listing(4, "Shop 4", 24, "2026-10-01"), is_cali=1),
                    dict(listing(1, "Shop 1", 9, "2026-10-01"), strain_id=2, strain_name="AMNESIA G-13",
                         strain_name_normalised="amnesia g-13")]
            (db / "shops.json").write_text(json.dumps(shops))
            (db / "active_offerings.json").write_text(json.dumps(rows))
            (db / "home_summary.json").write_text(json.dumps({"exported_at_utc": "2026-11-18T09:00:00+00:00"}))
            pages.build(root)
            city = (root / "coffeeshops/utrecht/index.html").read_text()
            self.assertIn("Typical price €10/g, Cali €22/g", city, "regular and Cali typical prices are apart")
            cali_shop = (root / "coffeeshops/utrecht/shop-3/index.html").read_text()
            self.assertIn('<span class="chip chip-cali">Cali</span>', cali_shop)
            self.assertNotIn("Above typical", cali_shop, "a Cali price is not judged against regular listings")
            self.assertIn("Amnesia G-13", (root / "coffeeshops/utrecht/shop-1/index.html").read_text())
            self.assertIn("4 shops</strong><small class=\"bar-meta\">typical €11/g · compare in Utrecht", city,
                          "a strain's city typical leaves Cali apart too")

    def test_generated_pages_share_the_site_navigation_settings_and_theme(self):
        html = pages.page(path="/x/", title="x", description="x", crumbs=[("Home", "/")], body="", dataset=None)
        head = html.split("</head>")[0]
        self.assertIn(pages.THEME_SCRIPT, head, "the theme applies before the page is drawn")
        self.assertNotIn(f'{pages.THEME_SCRIPT}" defer', head)
        self.assertIn(pages.SETTINGS_SCRIPT, head)
        self.assertIn(pages.POLISH_STYLESHEET, head)
        self.assertIn('class="app-mode-toggle"', html)
        self.assertIn('data-budfinder-settings-toggle>Settings</a>', html)
        not_found = (Path(pages.__file__).parent / "404.html").read_text(encoding="utf-8")
        for part in (pages.THEME_SCRIPT, pages.SETTINGS_SCRIPT, pages.STYLESHEET, "data-budfinder-settings-toggle"):
            self.assertIn(part, not_found)

    def test_a_strain_called_cali_is_kept_out_of_search_engines(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            db = root / "database"
            db.mkdir()
            shops = [{"shop_id": i, "shop_key": f"cs-{i}", "name": f"Shop {i}", "city": "Utrecht", "shop_url": "",
                      "show_in_admin": 1, "is_closed": 0, "menu_status": "processed", "address": "",
                      "source_menu_date": "2026-10-01"} for i in (1, 2)]
            rows = [dict(listing(i, f"Shop {i}", 18, "2026-10-01"), strain_id=9, strain_name="Cali",
                         strain_name_normalised="cali") for i in (1, 2)]
            rows += [listing(i, f"Shop {i}", 10, "2026-10-01") for i in (1, 2)]
            (db / "shops.json").write_text(json.dumps(shops))
            (db / "active_offerings.json").write_text(json.dumps(rows))
            (db / "home_summary.json").write_text(json.dumps({"exported_at_utc": "2026-11-18T09:00:00+00:00"}))
            pages.build(root)
            cali = (root / "strains/cali/index.html").read_text()
            self.assertIn('<meta name="robots" content="noindex, follow" />', cali)
            self.assertNotIn('rel="canonical"', cali)
            other = (root / "strains/same-strain/index.html").read_text()
            self.assertNotIn("noindex", other)
            self.assertIn('rel="canonical"', other)
            sitemap = (root / "sitemap.xml").read_text()
            self.assertNotIn("/strains/cali/", sitemap)
            self.assertIn("/strains/same-strain/", sitemap)


class InPlaceRebuildTests(unittest.TestCase):
    """Rebuilds update pages in place, so sync tools never see folders vanish."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        StaticPageTests.build(self)

    def tearDown(self):
        self.directory.cleanup()

    def test_second_run_leaves_unchanged_pages_alone_and_tidies_leftovers(self):
        page = self.root / "coffeeshops/utrecht/new-shop/index.html"
        os_times = (1_000_000_000, 1_000_000_000)
        import os
        os.utime(page, os_times)
        stale = self.root / "strains/gone-strain/index.html"
        stale.parent.mkdir(parents=True)
        stale.write_text("old page")
        (self.root / "strains/same-strain 2").mkdir()  # what iCloud leaves behind

        counts = pages.build(self.root)

        self.assertEqual(counts["files_written"], 0)
        self.assertEqual(counts["files_removed"], 1)
        self.assertEqual(page.stat().st_mtime, os_times[1], "an unchanged page is not rewritten")
        self.assertFalse(stale.parent.exists(), "a page that is no longer produced is removed")
        self.assertFalse((self.root / "strains/same-strain 2").exists(), "empty leftover folders are removed")
        self.assertTrue((self.root / "strains/same-strain/index.html").exists())

    def test_a_new_export_with_the_same_menus_changes_no_pages(self):
        later = "2026-11-20T17:10:30+00:00"
        for name in ("home_summary.json", "manifest.json"):
            path = self.root / "database" / name
            data = json.loads(path.read_text())
            data["exported_at_utc"] = later
            path.write_text(json.dumps(data))

        counts = pages.build(self.root)

        self.assertEqual(counts["files_written"], 1, "only the sitemap dates change, so uploads stay small")
        self.assertEqual(check_release.verify(self.root), [])

    def test_refuses_a_folder_it_did_not_create(self):
        (self.root / "strains" / pages.MARKER_FILE).unlink()
        with self.assertRaises(SystemExit):
            pages.build(self.root)


class AdminExportRebuildTests(unittest.TestCase):
    """The long-running admin app must build pages with the builder on disk, not its start-up copy."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        StaticPageTests.build(self)
        (self.root / "index.html").write_text("<!doctype html><title>Budfinder</title>", encoding="utf-8")

    def tearDown(self):
        self.directory.cleanup()

    def test_export_reloads_a_stale_page_builder(self):
        try:
            import coffeeshop_menu_app as admin
        except ModuleNotFoundError as exc:
            if exc.name == "flask":
                self.skipTest("Admin integration fixture requires Flask")
            raise
        (self.root / "database" / "release.json").unlink()

        def stale_build(root):
            raise RuntimeError("an outdated builder held in memory")

        pages.build = stale_build  # what the app holds if the file changed after start-up
        message = admin.build_static_pages_after_export(str(self.root / "database"))

        self.assertIn("Static pages rebuilt", message)
        self.assertIsNot(pages.build, stale_build, "the builder was reloaded from disk")
        self.assertEqual(check_release.verify(self.root), [], "the reloaded builder writes the release list")


class ClosedShopMenuTests(unittest.TestCase):
    def test_a_new_menu_in_a_closed_shops_folder_gets_a_page(self):
        # The menu site keeps Tyson 2.0's menus in the folder of Softland, which it replaced.
        shops = [
            {"shop_id": 1, "name": "Softland", "shop_key": "cs-softland", "is_closed": 1, "show_in_admin": 1},
            {"shop_id": 2, "name": "Leftover", "shop_key": "cs-leftover", "show_in_admin": 1,
             "image_url": "https://example.org/Softland/Menus/Softland20190927gts.jpg"},
            {"shop_id": 3, "name": "Tyson 2.0", "shop_key": "cs-tyson", "show_in_admin": 1,
             "image_url": "https://example.org/Softland/Menus/30378.jpg?from=Softland"},
        ]
        self.assertEqual(pages.unavailable_shop_ids(shops), {"1", "2"})


if __name__ == "__main__":
    unittest.main()
