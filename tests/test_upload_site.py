"""The one-command upload sends only what changed, in a safe order, with the release list last."""
import ftplib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import upload_site  # noqa: E402


class PlanTests(unittest.TestCase):
    def test_only_changed_files_in_asset_data_page_order_and_safe_deletions(self):
        local = {"styles/a.css": "new", "database/shops.json": "same", "coffeeshops/x/index.html": "new",
                 "index.html": "same", "images/new.png": "x", "images/already.png": "y",
                 "strains/kept/index.html": "same", "sitemap.xml": "new", "map.html": "new"}
        live = {"styles/a.css": "old", "database/shops.json": "same", "coffeeshops/x/index.html": "old",
                "index.html": "same", "strains/kept/index.html": "same", "strains/gone/index.html": "old",
                "scripts/retired.js": "old", "sitemap.xml": "old", "map.html": "old"}
        asked = []

        def on_server(paths):
            asked.extend(paths)
            return {"images/already.png"}

        uploads, deletions = upload_site.plan(local, live, on_server)

        self.assertEqual(uploads, ["images/new.png", "styles/a.css", "coffeeshops/x/index.html",
                                   "sitemap.xml", "map.html"])
        self.assertEqual(sorted(asked), ["images/already.png", "images/new.png"],
                         "only images the live release has never listed are size-checked")
        self.assertEqual(deletions, ["strains/gone/index.html"], "only generated pages are ever deleted")

    def test_nothing_to_send_when_live_matches(self):
        files = {"index.html": "a", "coffeeshops/x/index.html": "b"}
        self.assertEqual(upload_site.plan(files, dict(files)), ([], []))


class SftpBatchTests(unittest.TestCase):
    def test_batch_makes_folders_swaps_in_hidden_uploads_and_ends_with_the_release(self):
        batch = upload_site.sftp_batch(Path("/site"), ["strains/new/index.html"], ["strains/gone/index.html"],
                                       "public_html").splitlines()
        self.assertEqual(batch[0], '-mkdir "public_html/database"')
        self.assertIn('-mkdir "public_html/strains/new"', batch)
        put = batch.index('put "/site/strains/new/index.html" "public_html/strains/new/.index.html.uploading"')
        self.assertEqual(batch[put + 1], 'chmod 644 "public_html/strains/new/.index.html.uploading"',
                         "readable by the web server before it goes live, whatever the local permissions")
        self.assertEqual(batch[put + 2],
                         'rename "public_html/strains/new/.index.html.uploading" "public_html/strains/new/index.html"')
        self.assertLess(batch.index('-rm "public_html/strains/gone/index.html"'), len(batch) - 2)
        self.assertEqual(batch[-1], 'rename "public_html/database/.release.json.uploading" '
                                    '"public_html/database/release.json"')


class FakeFtp:
    def __init__(self, refuse_rename_over_existing=False):
        self.files = {"database/shops.json": b"old"}
        self.folders = set()
        self.log = []
        self.refuse = refuse_rename_over_existing

    def cwd(self, folder):
        self.log.append(("cwd", folder))

    def mkd(self, folder):
        if folder in self.folders:
            raise ftplib.error_perm("550 exists")
        self.folders.add(folder)

    def storbinary(self, command, handle):
        self.files[command.split(" ", 1)[1]] = handle.read()

    def sendcmd(self, command):
        self.log.append(("cmd", command))

    def rename(self, source, target):
        if self.refuse and target in self.files:
            raise ftplib.error_perm("553 exists")
        self.files[target] = self.files.pop(source)

    def delete(self, path):
        self.files.pop(path)

    def quit(self):
        pass


class FtpTargetTests(unittest.TestCase):
    def settings(self):
        return upload_site.Settings("ftp", "host", 21, "user", "public_html", "password", "https://x")

    def test_upload_goes_to_a_hidden_name_then_replaces_the_file(self):
        for refuse in (False, True):
            with self.subTest(server_refuses_rename_over_existing=refuse), tempfile.TemporaryDirectory() as folder:
                local = Path(folder) / "shops.json"
                local.write_bytes(b"new")
                fake = FakeFtp(refuse)
                target = upload_site.FtpTarget(self.settings(), "", connection=fake)
                target.put(local, "database/shops.json")
                self.assertEqual(fake.files, {"database/shops.json": b"new"})
                self.assertEqual(fake.log, [("cwd", "public_html"),
                                            ("cmd", "SITE CHMOD 644 database/.shops.json.uploading")])
                self.assertIn("database", fake.folders)


class SettingsTests(unittest.TestCase):
    def test_first_run_writes_a_template_and_missing_details_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "upload_settings.ini"
            with self.assertRaises(SystemExit):
                upload_site.load_settings(path)
            self.assertIn("protocol = sftp", path.read_text())
            self.assertNotIn("password =", path.read_text(), "the password never goes in this file")
            with self.assertRaises(SystemExit) as raised:
                upload_site.load_settings(path)
            self.assertIn("host, username", str(raised.exception))
            path.write_text("[server]\nprotocol = ftps\nhost = ftp.example.org\nusername = me\n"
                            "remote_folder = /public_html/\n")
            settings = upload_site.load_settings(path)
            self.assertEqual((settings.port, settings.remote_folder, settings.account),
                             (21, "public_html", "me@ftp.example.org"))


if __name__ == "__main__":
    unittest.main()
