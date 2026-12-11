#!/usr/bin/env python3
"""Publish budfinder.org with one command: only what changed, in a safe order.

    python3 scripts/upload_site.py              rebuild pages, upload the changes, check the live site
    python3 scripts/upload_site.py --dry-run    show what would be uploaded, change nothing
    python3 scripts/upload_site.py --forget-password    ask for the password again next time

How it decides what to send: the live database/release.json lists a fingerprint of
every public file as last published. Files whose local fingerprint differs are
uploaded; generated pages that are no longer built are deleted. Assets go first,
then data, then pages, and release.json last, so if an upload stops part-way,
running the command again finishes it.

Connection details live in upload_settings.ini beside index.html (never uploaded,
not in git). The password is not stored there: the first upload asks for it once
and keeps it in the macOS Keychain.
"""

from __future__ import annotations

import argparse
import configparser
import ftplib
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import check_release  # noqa: E402

SETTINGS_FILE = ROOT / "upload_settings.ini"
RELEASE = "database/release.json"
KEYCHAIN_SERVICE = "budfinder-upload"
GENERATED_FOLDERS = ("coffeeshops/", "strains/")
SIZE_CHECKED = (".png", ".webp", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".avif")

SETTINGS_TEMPLATE = """\
# Budfinder upload settings. Copy these from the saved site in your FTP app.
# Your password does NOT go here: the first upload asks for it once and keeps it
# in your Mac's Keychain. This file stays on your Mac and is never uploaded.

[server]
# sftp, ftps or ftp  (FileZilla calls these SFTP, "FTP over TLS" and FTP)
protocol = sftp
host =
# Leave blank for the usual port: 22 for sftp, 21 for ftp and ftps.
port =
username =
# The folder on the server that holds index.html, for example public_html.
# Leave blank if your FTP app opens straight into that folder.
remote_folder =
# Write the word password here, NOT your actual password: the first upload asks for that
# once and keeps it in the Keychain. Or write ssh-key if you sign in with an SSH key.
login = password

[site]
url = https://budfinder.org
"""


@dataclass
class Settings:
    protocol: str
    host: str
    port: int
    username: str
    remote_folder: str
    login: str
    site_url: str

    @property
    def account(self) -> str:
        return f"{self.username}@{self.host}"


def load_settings(path: Path = SETTINGS_FILE) -> Settings:
    if not path.is_file():
        path.write_text(SETTINGS_TEMPLATE, encoding="utf-8")
        raise SystemExit(f"First time: fill in {path.name} (next to index.html) with the details from your "
                         "FTP app, then run this command again.")
    parser = configparser.ConfigParser()
    parser.read(path, encoding="utf-8")
    server = parser["server"] if parser.has_section("server") else {}
    protocol = (server.get("protocol") or "").strip().lower()
    host = (server.get("host") or "").strip()
    username = (server.get("username") or "").strip()
    login = (server.get("login") or "password").strip().lower()
    missing = [name for name, value in (("protocol", protocol), ("host", host), ("username", username)) if not value]
    if missing:
        raise SystemExit(f"{path.name} still needs: {', '.join(missing)}.")
    if protocol not in ("sftp", "ftps", "ftp"):
        raise SystemExit(f"{path.name}: protocol must be sftp, ftps or ftp (not {protocol!r}).")
    if login not in ("password", "ssh-key"):
        raise SystemExit(f"{path.name}: set login to the word password (or ssh-key). Your actual password "
                         "doesn't go in this file: the first upload asks for it and keeps it in the Keychain.")
    port_text = (server.get("port") or "").strip()
    port = int(port_text) if port_text else (22 if protocol == "sftp" else 21)
    site_url = (parser.get("site", "url", fallback="https://budfinder.org") or "https://budfinder.org").strip()
    return Settings(protocol, host, port, username, (server.get("remote_folder") or "").strip().strip("/"),
                    login, site_url.rstrip("/"))


# ---------------------------------------------------------------- what to send

def upload_rank(path: str) -> int:
    """Assets before the data that uses them, data before pages, the homepage and friends last."""
    if path.startswith(("styles/", "scripts/", "images/", "static/")):
        return 0
    if path.startswith("database/"):
        return 1
    if path.startswith(GENERATED_FOLDERS) or path == "sitemap.xml":
        return 2
    return 3


def plan(local: Dict[str, str], live: Dict[str, str],
         already_on_server: Callable[[List[str]], set] = lambda paths: set()) -> Tuple[List[str], List[str]]:
    """Return (files to upload, pages to delete). release.json itself is sent separately, last."""
    changed = [path for path, digest in local.items() if live.get(path) != digest]
    # Files the live release has never listed (images, the first time) may already be on the
    # server: skip those whose size matches instead of re-sending 140 MB of logos and photos.
    unlisted = [path for path in changed if path not in live and path.lower().endswith(SIZE_CHECKED)]
    present = already_on_server(unlisted) if unlisted else set()
    uploads = sorted((path for path in changed if path not in present), key=lambda p: (upload_rank(p), p))
    deletions = sorted(path for path in live
                       if path not in local and path.startswith(GENERATED_FOLDERS) and path.endswith("/index.html"))
    return uploads, deletions


def read_live_release(site_url: str) -> Dict[str, str]:
    request = Request(f"{site_url}/{RELEASE}?upload_check=1",
                      headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"})
    try:
        with urlopen(request, timeout=20, context=check_release.ssl_context()) as response:
            return json.loads(response.read()).get("files", {})
    except HTTPError as error:
        if error.code == 404:
            return {}
        raise SystemExit(f"The live release list can't be read (HTTP {error.code}), so I can't tell what changed. "
                         "Replace it with:  python3 scripts/upload_site.py --resend database/release.json")


def sizes_match_on_server(site_url: str, root: Path) -> Callable[[List[str]], set]:
    def check(path: str) -> Optional[str]:
        request = Request(f"{site_url}/{path}", method="HEAD", headers={"Accept-Encoding": "identity"})
        try:
            with urlopen(request, timeout=15, context=check_release.ssl_context()) as response:
                length = response.headers.get("Content-Length")
        except (HTTPError, URLError, OSError):
            return None
        return path if length is not None and int(length) == (root / path).stat().st_size else None

    def lookup(paths: List[str]) -> set:
        with ThreadPoolExecutor(max_workers=8) as pool:
            return {path for path in pool.map(check, paths) if path}
    return lookup


# ---------------------------------------------------------------- password

def keychain_password(settings: Settings) -> str:
    def read() -> Optional[str]:
        result = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
                                 "-a", settings.account, "-w"], capture_output=True, text=True)
        return result.stdout.rstrip("\n") if result.returncode == 0 else None

    password = read()
    if password is None and not sys.stdin.isatty():
        raise SystemExit("No saved password yet. Run  python3 scripts/upload_site.py  once in Terminal "
                         "to save it in the Keychain; after that, publishing from the admin works.")
    if password is None:
        print(f"\nFirst upload: type the password for {settings.account}, then type it again to confirm.\n"
              "It is saved in your Mac's Keychain, so you won't be asked again.")
        subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", settings.account,
                        "-l", "Budfinder upload", "-w"], check=True)
        password = read()
    if not password:
        raise SystemExit("No password was saved, so nothing was uploaded.")
    return password


def forget_password(settings: Settings) -> None:
    subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", settings.account],
                   capture_output=True)
    print(f"Forgot the saved password for {settings.account}; the next upload asks for it again.")


# ---------------------------------------------------------------- transfers

def temporary_name(path: str) -> str:
    """Upload beside the target under a hidden name (the server answers 404 for dotfiles), then swap it in."""
    target = PurePosixPath(path)
    return str(target.with_name(f".{target.name}.uploading"))


def parent_folders(paths: Iterable[str]) -> List[str]:
    folders = set()
    for path in paths:
        parts = PurePosixPath(path).parts[:-1]
        folders.update("/".join(parts[:index]) for index in range(1, len(parts) + 1))
    return sorted(folders, key=lambda folder: (folder.count("/"), folder))


class FtpTarget:
    """FTP and FTPS (FTP over TLS) with Python's own ftplib."""

    def __init__(self, settings: Settings, password: str, connection: Optional[ftplib.FTP] = None):
        if connection is None:
            connection = ftplib.FTP_TLS() if settings.protocol == "ftps" else ftplib.FTP()
            connection.connect(settings.host, settings.port, timeout=60)
            connection.login(settings.username, password)
            if settings.protocol == "ftps":
                connection.prot_p()
        self.ftp = connection
        if settings.remote_folder:
            self.ftp.cwd(settings.remote_folder)
        self.folders: set = set()

    def make_folders(self, paths: Iterable[str]) -> None:
        for folder in parent_folders(paths):
            if folder in self.folders:
                continue
            try:
                self.ftp.mkd(folder)
            except ftplib.error_perm:
                pass  # already there
            self.folders.add(folder)

    def put(self, local: Path, path: str) -> None:
        self.make_folders([path])
        temporary = temporary_name(path)
        with local.open("rb") as handle:
            self.ftp.storbinary(f"STOR {temporary}", handle)
        try:
            self.ftp.sendcmd(f"SITE CHMOD 644 {temporary}")  # readable by the web server
        except ftplib.all_errors:
            pass  # not every FTP server supports it; their default is normally readable already
        try:
            self.ftp.rename(temporary, path)
        except ftplib.error_perm:
            # Some servers will not rename over an existing file.
            try:
                self.ftp.delete(path)
            except ftplib.error_perm:
                pass
            self.ftp.rename(temporary, path)

    def delete_pages(self, paths: List[str]) -> None:
        for path in paths:
            try:
                self.ftp.delete(path)
            except ftplib.error_perm:
                pass
        for folder in sorted({str(PurePosixPath(p).parent) for p in paths}, key=lambda f: -f.count("/")):
            try:
                self.ftp.rmd(folder)
            except ftplib.error_perm:
                pass

    def close(self) -> None:
        try:
            self.ftp.quit()
        except (ftplib.all_errors):
            self.ftp.close()


def sftp_batch(root: Path, uploads: List[str], deletions: List[str], remote_folder: str,
               last: str = RELEASE) -> str:
    """Commands for the macOS sftp tool, ending with the release list.

    A leading '-' lets that one command fail (a folder that already exists); any other
    failure stops the batch before the release list, so a rerun finishes the job."""
    def remote(path: str) -> str:
        return f"{remote_folder}/{path}" if remote_folder else path

    def quote(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def send(path: str) -> List[str]:
        # sftp copies the local file's permissions; 644 lets the web server read it whatever they were.
        return [f"put {quote(str(root / path))} {quote(remote(temporary_name(path)))}",
                f"chmod 644 {quote(remote(temporary_name(path)))}",
                f"rename {quote(remote(temporary_name(path)))} {quote(remote(path))}"]

    lines = [f"-mkdir {quote(remote(folder))}" for folder in parent_folders(uploads + [last])]
    for path in uploads:
        lines += send(path)
    lines += [f"-rm {quote(remote(path))}" for path in deletions]
    lines += [f"-rmdir {quote(remote(folder))}"
              for folder in sorted({str(PurePosixPath(p).parent) for p in deletions}, key=lambda f: -f.count("/"))]
    lines += send(last)
    return "\n".join(lines) + "\n"


def run_sftp(settings: Settings, batch: str) -> None:
    with tempfile.TemporaryDirectory(prefix="budfinder-upload-") as folder:
        batch_file = Path(folder) / "commands.txt"
        batch_file.write_text(batch, encoding="utf-8")
        command = ["sftp", "-P", str(settings.port), "-o", "StrictHostKeyChecking=accept-new"]
        environment = dict(os.environ)
        if settings.login == "password":
            keychain_password(settings)  # make sure it is saved before ssh asks
            askpass = Path(folder) / "askpass.sh"
            askpass.write_text("#!/bin/sh\nexec /usr/bin/security find-generic-password -s "
                               f"{shlex.quote(KEYCHAIN_SERVICE)} -a {shlex.quote(settings.account)} -w\n",
                               encoding="utf-8")
            askpass.chmod(stat.S_IRWXU)
            # -b switches password prompts off, and ssh keeps the first value it is given,
            # so these must come before -b for the Keychain helper to answer the prompt.
            command += ["-o", "BatchMode=no", "-o", "PreferredAuthentications=password,keyboard-interactive"]
            environment.update(SSH_ASKPASS=str(askpass), SSH_ASKPASS_REQUIRE="force",
                               DISPLAY=environment.get("DISPLAY", ":0"))
        command += ["-b", str(batch_file), settings.account]
        result = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL)
        if result.returncode != 0:
            raise SystemExit("The upload stopped before finishing (see the message above). Nothing is broken: "
                             "the live site keeps its old release list, so run the same command again to finish.")


# ---------------------------------------------------------------- main

def rebuild_pages() -> None:
    import build_static_pages
    counts = build_static_pages.build(ROOT)
    print(f"Pages checked: {counts['files_written']} updated, {counts['files_unchanged']} unchanged, "
          f"{counts['files_removed']} removed.")


def describe(uploads: List[str], deletions: List[str]) -> str:
    groups: Dict[str, int] = {}
    for path in uploads:
        key = path.split("/")[0] if "/" in path else "site files"
        groups[key] = groups.get(key, 0) + 1
    parts = [f"{count} in {name}" for name, count in sorted(groups.items())]
    text = f"{len(uploads)} file(s) to upload" + (f" ({', '.join(parts)})" if parts else "")
    if deletions:
        text += f", {len(deletions)} old page(s) to remove"
    return text


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="show what would change and upload nothing")
    parser.add_argument("--forget-password", action="store_true", help="remove the saved password and stop")
    parser.add_argument("--resend", nargs="+", metavar="PATH",
                        help="upload these files again even if unchanged (the release list always follows)")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except SystemExit as unfinished:
        if not args.dry_run:
            raise
        print(f"{unfinished} (A dry run works without them.)")
        settings = Settings("ftp", "", 21, "", "", "password", "https://budfinder.org")
    if args.forget_password:
        forget_password(settings)
        return 0

    rebuild_pages()
    problems = check_release.verify(ROOT)
    if problems:
        print("The local files don't agree with each other yet, so nothing was uploaded:", file=sys.stderr)
        print("\n".join(problems[:10]), file=sys.stderr)
        print("Run an export in the admin app (or python3 build_static_pages.py), then try again.", file=sys.stderr)
        return 1

    local = json.loads((ROOT / RELEASE).read_text(encoding="utf-8"))["files"]
    if args.resend:
        wanted = [path.strip("/") for path in args.resend]
        unknown = [path for path in wanted if path != RELEASE and path not in local]
        if unknown:
            print(f"Not part of the site, so not sent: {', '.join(unknown)}", file=sys.stderr)
            return 1
        uploads = sorted((p for p in wanted if p != RELEASE), key=lambda p: (upload_rank(p), p))
        deletions: List[str] = []
        live = {}
    else:
        live = read_live_release(settings.site_url)
        print("Comparing with the live site…")
        uploads, deletions = plan(local, live, sizes_match_on_server(settings.site_url, ROOT))
    release_changed = bool(args.resend or uploads or deletions) or live != local
    if not release_changed:
        print("The live site is already up to date. Nothing to upload.")
        return 0
    print(describe(uploads, deletions) + ", then the release list.")
    if args.dry_run:
        for path in uploads[:40]:
            print(f"  upload  {path}")
        if len(uploads) > 40:
            print(f"  … and {len(uploads) - 40} more")
        for path in deletions:
            print(f"  delete  {path}")
        print("Dry run: nothing was uploaded.")
        return 0

    every_upload = uploads + [RELEASE]
    if settings.protocol == "sftp":
        run_sftp(settings, sftp_batch(ROOT, uploads, deletions, settings.remote_folder))
    else:
        target = FtpTarget(settings, keychain_password(settings))
        try:
            for number, path in enumerate(uploads, 1):
                target.put(ROOT / path, path)
                if number % 25 == 0 or number == len(uploads):
                    print(f"  {number}/{len(uploads)} uploaded")
            target.delete_pages(deletions)
            target.put(ROOT / RELEASE, RELEASE)
        except ftplib.error_perm as error:
            raise SystemExit(f"The server refused a file ({error}). Check remote_folder in {SETTINGS_FILE.name}; "
                             "run the command again to finish.")
        finally:
            target.close()

    print(f"Uploaded {len(every_upload)} file(s). Checking the live site…")
    try:
        errors = check_release.verify(ROOT, settings.site_url)
    except (HTTPError, URLError, OSError, ValueError) as error:
        errors = [f"The live check couldn't read the site ({error})."]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        print("Some files may still be cached; if this persists, run the command again.", file=sys.stderr)
        return 1
    print("Done: the live site matches this release.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
