#!/usr/bin/env python3
"""
coffeeshop_menu_app.py

A keyboard-friendly Flask app for building and maintaining a coffeeshop strain database
from menu images.

You run a separate scraper that:
- discovers shops
- downloads every image belonging to the latest menu for each shop
- updates the shared SQLite database tables `shops` and `menus`
You can also trigger this scraper from the in-app main menu (Check for new menus).

This app then lets you:
- View every image in a shop's current menu
- Rapidly enter strains on the current menu into `menu_entries`
- Maintain the grower choices used during entry
- Edit / delete current menu entries
- Browse the current database via a read-only browser page

Entry names are local to the shop being edited. Changing a name selects or creates
the matching strain without renaming shared records. The separate consolidation
tool is the explicit workflow for database-wide typo corrections and merges.

- Finish a menu to reconcile the long-term `shop_offerings` catalogue
  (set active, auto-discontinue missing, and mark menu processed)
- Manually set offering status (active/inactive) and keep inactive rows at the
  bottom of the list

Run
---
  pip install flask
  python coffeeshop_menu_app.py --db database/coffeeshops.sqlite
  open http://127.0.0.1:5000

Hotkeys
-------
While NOT typing in a field:
- Enter         : save current entry (submits the form)
- N / P         : next / previous *new* menu in the queue
- /             : focus strain input

Notes
-----
- Price comparisons use a normalized per-gram value, while the original pack price
  and pack weight are also stored for jar-only listings.
- HTML templates are embedded; entry-screen helpers live in static/.

Version
-------
v6-shop-local-entry-edits
"""

from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from flask import Flask, Response, jsonify, redirect, render_template_string, request, send_file, url_for
from price_history import build_price_history
import price_checks

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------

VALID_BASE_TYPES = ["sativa", "indica", "hybrid", "hash"]

DEFAULT_CURRENCY = "€"
DEFAULT_UNIT = "g"  # Unit fixed to grams
SUPPORTED_CURRENCIES = ["€", "£", "$"]
KNOWN_GROWERS = ["Doja", "Wizard Trees"]
KNOWN_PACKAGE_WEIGHTS = [1.0, 3.5]
DEFAULT_DATABASE_DIR = "database"
DEFAULT_SHOPS_CSV = os.path.join(DEFAULT_DATABASE_DIR, "csd.csv")
DEFAULT_MENUS_DIR = "menus_downloaded"
DEFAULT_SCRAPER_SCRIPT = "scrape_update_menus.py"
DEFAULT_BFWATCH_DIR = os.environ.get(
    "BFWATCH_DIR",
    os.path.join(os.path.expanduser("~"), "Documents", "Arduino", "bfwatch"),
)
MIN_KNOWN_MENU_HASHES_BEFORE_SCRAPE = 100
MIN_ACTIVE_OFFERINGS_BEFORE_SCRAPE = 100
MAX_CLOSED_LABEL_MISMATCHES_BEFORE_SCRAPE = 5
DEFAULT_LOCATION_FILES = {
    "Alkmaar": "Alkmaar.csv",
    "Amsterdam": "amsterdamLoc.csv",
    "Den Haag": "denHaag.csv",
    "Haarlem": "Haarlem.csv",
    "Maastricht": "Maastricht.csv",
    "Rotterdam": "Rotterdam.csv",
    "Tilburg": "Tilburg.csv",
    "Utrecht": "utrechtLoc.csv",
}
MASTER_LOCATION_FIELDS = [
    "shop_id",
    "name",
    "lat",
    "lng",
    "city",
    "city_slug",
    "province",
    "address",
    "postcode",
    "website",
    "shop_key",
    "logo",
    "visited",
    "rating",
    "status",
]


# -----------------------------------------------------------------------------
# Time helpers
# -----------------------------------------------------------------------------

def utc_now_iso() -> str:
    """Return current UTC time as an ISO8601 string."""
    return datetime.now(timezone.utc).isoformat()


# -----------------------------------------------------------------------------
# Scraper helpers
# -----------------------------------------------------------------------------

def parse_scrape_summary(text: str) -> Dict[str, int]:
    """Parse summary counts from scrape_update_menus.py output."""
    summary = {"new": 0, "unchanged": 0, "errors": 0}
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = re.match(r"New menus:\s*(\d+)", line)
        if m:
            summary["new"] = int(m.group(1))
            continue
        m = re.match(r"Unchanged:\s*(\d+)", line)
        if m:
            summary["unchanged"] = int(m.group(1))
            continue
        m = re.match(r"Errors:\s*(\d+)", line)
        if m:
            summary["errors"] = int(m.group(1))
    return summary


def run_scrape_update(
    scraper_path: str,
    shops_csv: str,
    db_path: str,
    out_dir: str,
    cwd: Optional[str] = None,
) -> Dict[str, object]:
    """Run scrape_update_menus.py and return a structured result."""
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, scraper_path, "--shops", shops_csv, "--db", db_path, "--out-dir", out_dir],
            cwd=cwd,
            capture_output=True,
            text=True,
        )
    except Exception as exc:
        return {
            "ok": False,
            "returncode": None,
            "stdout": "",
            "stderr": str(exc),
            "duration_s": time.monotonic() - start,
            "summary": {"new": 0, "unchanged": 0, "errors": 0},
        }

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "duration_s": time.monotonic() - start,
        "summary": parse_scrape_summary(stdout),
    }


def run_watch_update(
    watch_dir: str,
    db_path: str,
    locations_path: str,
    *,
    upload: bool = False,
    dry_run: bool = False,
    port: str = "",
) -> Dict[str, object]:
    """Generate BFWatch data and optionally upload the complete menu package."""
    watch_dir = os.path.abspath(watch_dir)
    generator_path = os.path.join(watch_dir, "generate_watch_data.py")
    uploader_path = os.path.join(watch_dir, "upload_watch_map.py")
    missing = [
        path
        for path in (watch_dir, generator_path, uploader_path, db_path, locations_path)
        if not os.path.exists(path)
    ]
    if missing:
        return {
            "ok": False,
            "stage": "preflight",
            "returncode": None,
            "stdout": "",
            "stderr": "Missing required path(s):\n- " + "\n- ".join(missing),
            "duration_s": 0.0,
            "uploaded": False,
        }

    started = time.monotonic()
    generate_command = [
        sys.executable,
        generator_path,
        "--database",
        os.path.abspath(db_path),
        "--locations",
        os.path.abspath(locations_path),
        "--header-output",
        os.path.join(watch_dir, "bfwatch_data.h"),
        "--json-output",
        os.path.join(watch_dir, "bfwatch_data.json"),
        "--menus-output",
        os.path.join(watch_dir, "watch_menus", "menus.bin"),
    ]
    try:
        generated = subprocess.run(
            generate_command,
            cwd=watch_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except Exception as exc:
        return {
            "ok": False,
            "stage": "generate",
            "returncode": None,
            "stdout": "",
            "stderr": str(exc),
            "duration_s": time.monotonic() - started,
            "uploaded": False,
        }

    if generated.returncode != 0 or not upload:
        return {
            "ok": generated.returncode == 0,
            "stage": "generate",
            "returncode": generated.returncode,
            "stdout": generated.stdout or "",
            "stderr": generated.stderr or "",
            "duration_s": time.monotonic() - started,
            "uploaded": False,
        }

    upload_command = [sys.executable, uploader_path, "--menus-only"]
    if dry_run:
        upload_command.append("--dry-run")
    if port:
        upload_command.extend(["--port", port])
    try:
        uploaded = subprocess.run(
            upload_command,
            cwd=watch_dir,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except Exception as exc:
        return {
            "ok": False,
            "stage": "upload",
            "returncode": None,
            "stdout": generated.stdout or "",
            "stderr": str(exc),
            "duration_s": time.monotonic() - started,
            "uploaded": False,
        }

    upload_ok = uploaded.returncode == 0
    upload_error = uploaded.stderr or ""
    if upload_ok and not dry_run:
        acknowledgements = [
            line for line in (uploaded.stdout or "").splitlines()
            if "BFMAP_DONE_OK" in line
        ]
        if not acknowledgements or "menus=1" not in acknowledgements[-1].split():
            upload_ok = False
            upload_error = "\n".join(filter(None, (
                upload_error,
                "The watch did not confirm loading the menu package. "
                "It may still be showing old built-in menus; update its firmware and retry.",
            )))

    return {
        "ok": upload_ok,
        "stage": "upload",
        "returncode": uploaded.returncode,
        "stdout": "\n".join(part for part in (generated.stdout, uploaded.stdout) if part),
        "stderr": "\n".join(part for part in (generated.stderr, upload_error) if part),
        "duration_s": time.monotonic() - started,
        "uploaded": upload_ok and not dry_run,
        "dry_run": dry_run,
    }


def canonical_scrape_paths(base_dir: str) -> Tuple[str, str]:
    """Return the expected DB and CSV paths for the shared data workflow."""
    return (
        os.path.abspath(os.path.join(base_dir, DEFAULT_DATABASE_DIR, "coffeeshops.sqlite")),
        os.path.abspath(os.path.join(base_dir, DEFAULT_SHOPS_CSV)),
    )


def scrape_preflight_errors(db_path: str, shops_csv: str, base_dir: str) -> List[str]:
    """Detect path/state problems before a scrape can mutate menu status."""
    expected_db, expected_csv = canonical_scrape_paths(base_dir)
    db_path = os.path.abspath(db_path)
    shops_csv = os.path.abspath(shops_csv)
    errors: List[str] = []

    if db_path != expected_db:
        errors.append(f"DB path is {db_path}; expected {expected_db}.")
    if shops_csv != expected_csv:
        errors.append(f"Shops CSV is {shops_csv}; expected {expected_csv}.")
    if not os.path.exists(db_path):
        errors.append(f"DB file does not exist: {db_path}.")
    if not os.path.exists(shops_csv):
        errors.append(f"Shops CSV does not exist: {shops_csv}.")

    if os.path.exists(shops_csv):
        with open(shops_csv, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        if len(rows) < 100:
            errors.append(f"Shops CSV has only {len(rows)} rows; expected the full shop catalogue.")
        closed_mismatches = [
            row.get("name", "").strip() or "(unnamed shop)"
            for row in rows
            if "(closed)" in (row.get("address", "") or "").lower()
            and str(row.get("is_closed", "")).strip().lower() not in {"1", "true", "yes"}
        ]
        if len(closed_mismatches) > MAX_CLOSED_LABEL_MISMATCHES_BEFORE_SCRAPE:
            sample = ", ".join(closed_mismatches[:5])
            errors.append(
                f"Shops CSV has {len(closed_mismatches)} closed-labelled row(s) marked open, e.g. {sample}."
            )

    if os.path.exists(db_path):
        c: Optional[sqlite3.Connection] = None
        try:
            c = db_connect(db_path)
            visible_new = int(
                c.execute(
                    """
                    SELECT COUNT(*) AS n
                    FROM menus m
                    JOIN shops s ON s.id = m.shop_id
                    WHERE m.status = 'new'
                      AND COALESCE(s.show_in_admin, 1) = 1
                      AND COALESCE(s.is_closed, 0) = 0;
                    """
                ).fetchone()["n"]
            )
            known_hashes = int(
                c.execute(
                    """
                    SELECT COUNT(*) AS n
                    FROM menus
                    WHERE TRIM(COALESCE(sha256, '')) <> ''
                      AND COALESCE(bytes, 0) > 0;
                    """
                ).fetchone()["n"]
            )
            active_offerings = int(
                c.execute("SELECT COUNT(*) AS n FROM shop_offerings WHERE status = 'active';").fetchone()["n"]
            )
            if visible_new:
                errors.append(f"{visible_new} visible menu(s) are already queued as new; process or clear them first.")
            if known_hashes < MIN_KNOWN_MENU_HASHES_BEFORE_SCRAPE:
                errors.append(f"DB has only {known_hashes} known menu hash(es); expected an established DB.")
            if active_offerings < MIN_ACTIVE_OFFERINGS_BEFORE_SCRAPE:
                errors.append(f"DB has only {active_offerings} active offering(s); expected an established DB.")
        except sqlite3.Error as exc:
            errors.append(f"Could not inspect DB before scrape: {exc}")
        finally:
            if c is not None:
                c.close()

    return errors


def backup_db_before_scrape(db_path: str, base_dir: str) -> str:
    """Create a recoverable SQLite backup before scrape_update_menus mutates state."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = os.path.join(base_dir, "recovery_backups", f"{stamp}-before-menu-scrape")
    os.makedirs(backup_dir, exist_ok=True)
    backup_path = os.path.join(backup_dir, os.path.basename(db_path))

    source = sqlite3.connect(db_path)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return backup_path


# -----------------------------------------------------------------------------
# JSON export helpers (for static frontends / GitHub Pages)
# -----------------------------------------------------------------------------

def slug_token(text: str) -> str:
    """Return a lowercase URL/file-safe token."""
    t = (text or "").strip().lower()
    t = re.sub(r"[^a-z0-9]+", "-", t)
    t = re.sub(r"-+", "-", t).strip("-")
    return t or "unknown"


def derive_shop_key(name: str, city: str, shop_url: str) -> str:
    """Derive a stable key for linking CSV rows to DB shops.

    Priority:
    1) shop_url path basename (best stable identifier for this dataset)
    2) name+city slug fallback
    """
    path = urlparse(shop_url or "").path or ""
    base = os.path.basename(path).strip().lower()
    if base.endswith(".html"):
        base = base[:-5]
    if base:
        return slug_token(base)
    return slug_token(f"{name}-{city}")


def json_dump(path: str, data: Any, compact: bool = False) -> None:
    """Write JSON with UTF-8 encoding.

    Large public data files are written compactly: browsers download and parse
    them on every map visit, and indentation roughly doubles their size.
    """
    with open(path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def parse_csv_bool(raw: object, default: bool = False) -> bool:
    """Parse the loose truthy/falsey values used across the CSV files."""
    text = str(raw or "").strip().lower()
    if not text:
        return default
    return text in {"1", "true", "t", "yes", "y", "on"}


def csv_bool(value: bool, *, style: str = "01") -> str:
    """Serialize a boolean in the style expected by a target CSV."""
    if style == "yn":
        return "y" if value else "n"
    return "1" if value else "0"


def normalise_url_path(url: object) -> str:
    """Return a stable host/path join key for catalog/map matching."""
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = (parsed.path or "").rstrip("/").lower()
    return f"{host}{path}" if host else path


def read_csv_rows(path: str, *, encoding: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read a CSV and return headers plus rows."""
    with open(path, "r", encoding=encoding, newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), [dict(r) for r in reader]


def write_csv_rows(path: str, fieldnames: List[str], rows: List[Dict[str, str]], *, encoding: str) -> None:
    """Write rows back using the existing CSV family conventions."""
    with open(path, "w", encoding=encoding, newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def atomic_write_csv_rows(
    path: str,
    fieldnames: List[str],
    rows: List[Dict[str, str]],
    *,
    encoding: str,
) -> None:
    """Replace a CSV atomically so an interrupted admin save cannot truncate it."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding=encoding,
            newline="",
            dir=directory,
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = f.name
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.chmod(temp_path, 0o644)  # temp files start private; the web server must be able to read uploads
        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def atomic_json_dump(path: str, data: Any) -> None:
    """Replace a JSON document atomically."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=directory,
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temp_path = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(temp_path, 0o644)  # temp files start private; the web server must be able to read uploads
        os.replace(temp_path, path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def location_index_path(base_dir: str) -> str:
    return os.path.join(base_dir, DEFAULT_DATABASE_DIR, "locations", "index.json")


def read_location_index(base_dir: str) -> Dict[str, Any]:
    with open(location_index_path(base_dir), "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("The locations index must be a JSON object.")
    return data


def master_location_catalog_path(base_dir: str) -> str:
    """Resolve the nationwide catalogue declared by locations/index.json."""
    index = read_location_index(base_dir)
    filename = str(index.get("master") or "coffeeshops.csv").strip()
    if not filename or os.path.basename(filename) != filename:
        raise ValueError("The master locations filename in index.json is invalid.")
    return os.path.join(base_dir, DEFAULT_DATABASE_DIR, "locations", filename)


def read_master_location_catalog(base_dir: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read the nationwide shop list used by the public map."""
    fieldnames, rows = read_csv_rows(master_location_catalog_path(base_dir), encoding="utf-8-sig")
    for field in MASTER_LOCATION_FIELDS:
        ensure_field(fieldnames, rows, field, "")
    return fieldnames, rows


def clean_location_coordinate(raw: object, *, latitude: bool) -> str:
    label = "Latitude" if latitude else "Longitude"
    try:
        value = float(str(raw or "").strip().replace(",", "."))
    except ValueError as exc:
        raise ValueError(f"{label} must be a number.") from exc
    low, high = (-90.0, 90.0) if latitude else (-180.0, 180.0)
    if not low <= value <= high:
        raise ValueError(f"{label} must be between {low:g} and {high:g}.")
    return f"{value:.8f}".rstrip("0").rstrip(".")


def clean_location_logo(raw: object) -> str:
    """Accept a logo filename, never a path outside images/logos."""
    value = re.sub(r"\s+", " ", str(raw or "").strip())
    if not value:
        return ""
    if os.path.basename(value) != value or "/" in value or "\\" in value:
        raise ValueError("Picture must be a filename only, not a folder path.")
    if not re.fullmatch(r"[^\x00-\x1f]+\.(?:png|jpe?g|webp|svg)", value, flags=re.IGNORECASE):
        raise ValueError("Picture must be a PNG, JPG, JPEG, WEBP, or SVG filename.")
    return value


def clean_location_website(raw: object) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Website must be a complete http:// or https:// address.")
    return value


def infer_master_location_province(
    city_slug: str,
    rows: List[Dict[str, str]],
) -> str:
    for row in rows:
        if str(row.get("city_slug") or "").strip() == city_slug:
            province = str(row.get("province") or "").strip()
            if province:
                return province
    return ""


def build_master_location_values(
    values: Dict[str, Any],
    rows: List[Dict[str, str]],
    *,
    current_shop_key: str = "",
) -> Dict[str, str]:
    """Validate and normalise editable nationwide-catalogue fields."""
    name = re.sub(r"\s+", " ", str(values.get("name") or "").strip())
    city = re.sub(r"\s+", " ", str(values.get("city") or "").strip())
    if not name:
        raise ValueError("Shop name is required.")
    if not city:
        raise ValueError("Town or city is required.")
    if len(name) > 120 or len(city) > 80:
        raise ValueError("Shop name or town is too long.")

    city_slug = slug_token(city)
    for row in rows:
        if str(row.get("city_slug") or "").strip() == city_slug:
            city = str(row.get("city") or city).strip() or city
            break
    for row in rows:
        if str(row.get("shop_key") or "").strip() == current_shop_key:
            continue
        if (
            str(row.get("city_slug") or "").strip() == city_slug
            and slug_token(str(row.get("name") or "")) == slug_token(name)
        ):
            raise ValueError("A shop with that name already exists in this town.")
    province = re.sub(r"\s+", " ", str(values.get("province") or "").strip())
    if not province:
        province = infer_master_location_province(city_slug, rows)
    if not province:
        raise ValueError("Province is required when adding the first shop in a new town.")

    website = clean_location_website(values.get("website"))
    website_key = normalise_url_path(website)
    if website_key:
        for row in rows:
            if str(row.get("shop_key") or "").strip() == current_shop_key:
                continue
            if normalise_url_path(row.get("website")) == website_key:
                raise ValueError("That website is already used by another nationwide shop.")

    return {
        "name": name,
        "lat": clean_location_coordinate(values.get("lat"), latitude=True),
        "lng": clean_location_coordinate(values.get("lng"), latitude=False),
        "city": city,
        "city_slug": city_slug,
        "province": province,
        "address": re.sub(r"\s+", " ", str(values.get("address") or "").strip())[:180],
        "postcode": re.sub(r"\s+", " ", str(values.get("postcode") or "").strip()).upper()[:20],
        "website": website,
        "logo": clean_location_logo(values.get("logo")),
    }


def sync_location_index_metadata(base_dir: str, rows: List[Dict[str, str]]) -> None:
    """Keep city counts/centres accurate and register newly entered towns."""
    index = read_location_index(base_dir)
    cities = index.get("cities")
    if not isinstance(cities, list):
        cities = []
        index["cities"] = cities

    open_by_slug: Dict[str, List[Dict[str, str]]] = {}
    all_by_slug: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        slug = str(row.get("city_slug") or "").strip()
        if not slug:
            continue
        all_by_slug.setdefault(slug, []).append(row)
        if str(row.get("status") or "open").strip().lower() != "closed":
            open_by_slug.setdefault(slug, []).append(row)

    registered = {
        str(city.get("slug") or "").strip(): city
        for city in cities
        if isinstance(city, dict) and str(city.get("slug") or "").strip()
    }
    for slug, slug_rows in all_by_slug.items():
        if slug in registered:
            continue
        city = {
            "name": str(slug_rows[0].get("city") or slug).strip(),
            "slug": slug,
            "file": "",
            "shop_count": 0,
            "center": [0, 0],
        }
        cities.append(city)
        registered[slug] = city

    for slug, city in registered.items():
        open_rows = open_by_slug.get(slug, [])
        city["shop_count"] = len(open_rows)
        coordinates: List[Tuple[float, float]] = []
        for row in open_rows:
            try:
                coordinates.append((float(row.get("lat") or ""), float(row.get("lng") or "")))
            except ValueError:
                continue
        if coordinates:
            city["center"] = [
                round(sum(lat for lat, _lng in coordinates) / len(coordinates), 6),
                round(sum(lng for _lat, lng in coordinates) / len(coordinates), 6),
            ]

    atomic_json_dump(location_index_path(base_dir), index)


def write_master_location_catalog(
    base_dir: str,
    fieldnames: List[str],
    rows: List[Dict[str, str]],
) -> None:
    """Save the live nationwide catalogue and its derived location metadata."""
    for field in MASTER_LOCATION_FIELDS:
        if field not in fieldnames:
            fieldnames.append(field)
    atomic_write_csv_rows(
        master_location_catalog_path(base_dir),
        fieldnames,
        rows,
        encoding="utf-8-sig",
    )
    sync_location_index_metadata(base_dir, rows)


def ensure_field(fieldnames: List[str], rows: List[Dict[str, str]], field: str, default: str) -> None:
    """Add a field to an in-memory CSV table if it does not exist yet."""
    if field not in fieldnames:
        fieldnames.append(field)
    for row in rows:
        row.setdefault(field, default)


def read_catalog_rows(path: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read the master shop catalog and ensure status fields exist."""
    fieldnames, rows = read_csv_rows(path, encoding="utf-8-sig")
    ensure_field(fieldnames, rows, "show_in_admin", "1")
    ensure_field(fieldnames, rows, "is_closed", "0")
    return fieldnames, rows


def write_catalog_rows(path: str, fieldnames: List[str], rows: List[Dict[str, str]]) -> None:
    """Write the master shop catalog."""
    write_csv_rows(path, fieldnames, rows, encoding="utf-8")


def location_csv_paths(base_dir: str) -> Dict[str, str]:
    """Return the live location CSV paths keyed by city."""
    return {
        city: os.path.join(base_dir, DEFAULT_DATABASE_DIR, "locations", filename)
        for city, filename in DEFAULT_LOCATION_FILES.items()
    }


def read_location_tables(base_dir: str) -> Dict[str, Tuple[List[str], List[Dict[str, str]]]]:
    """Read live map CSVs and ensure the closure field exists in memory."""
    tables: Dict[str, Tuple[List[str], List[Dict[str, str]]]] = {}
    for city, path in location_csv_paths(base_dir).items():
        fieldnames, rows = read_csv_rows(path, encoding="latin-1")
        ensure_field(fieldnames, rows, "shop_key", "")
        ensure_field(fieldnames, rows, "Closed", "n")
        tables[city] = (fieldnames, rows)
    return tables


def write_location_table(
    base_dir: str,
    city: str,
    fieldnames: List[str],
    rows: List[Dict[str, str]],
) -> None:
    """Write one live map CSV."""
    path = location_csv_paths(base_dir)[city]
    write_csv_rows(path, fieldnames, rows, encoding="latin-1")


def flatten_location_tables(
    tables: Dict[str, Tuple[List[str], List[Dict[str, str]]]]
) -> List[Dict[str, str]]:
    """Return location rows with their source city attached."""
    out: List[Dict[str, str]] = []
    for city, (_fieldnames, rows) in tables.items():
        for row in rows:
            item = dict(row)
            item["map_city"] = city
            out.append(item)
    return out


def build_shop_coverage(
    catalog_rows: List[Dict[str, str]],
    master_rows: List[Dict[str, str]],
) -> Dict[str, Any]:
    """Summarise csd.csv ↔ nationwide-master drift for the admin UI."""
    active_catalog = [
        row
        for row in catalog_rows
        if parse_csv_bool(row.get("show_in_admin"), default=True)
        and not parse_csv_bool(row.get("is_closed"), default=False)
    ]
    closed_catalog = [row for row in catalog_rows if parse_csv_bool(row.get("is_closed"), default=False)]
    open_map = [
        row
        for row in master_rows
        if str(row.get("status") or "open").strip().lower() != "closed"
    ]
    closed_map = [
        row
        for row in master_rows
        if str(row.get("status") or "open").strip().lower() == "closed"
    ]

    catalog_by_key = {
        derive_shop_key(row.get("name", ""), row.get("city", ""), row.get("shop_url", "")): row
        for row in catalog_rows
    }
    catalog_by_url = {
        normalise_url_path(row.get("shop_url")): row
        for row in catalog_rows
        if normalise_url_path(row.get("shop_url"))
    }
    map_by_key = {
        str(row.get("shop_key") or "").strip(): row
        for row in master_rows
        if str(row.get("shop_key") or "").strip()
    }
    map_by_url = {
        normalise_url_path(row.get("website")): row
        for row in master_rows
        if normalise_url_path(row.get("website"))
    }

    def master_match(catalog_row: Dict[str, str]) -> Optional[Dict[str, str]]:
        key = derive_shop_key(
            catalog_row.get("name", ""),
            catalog_row.get("city", ""),
            catalog_row.get("shop_url", ""),
        )
        return map_by_key.get(key) or map_by_url.get(normalise_url_path(catalog_row.get("shop_url")))

    def catalog_match(map_row: Dict[str, str]) -> Optional[Dict[str, str]]:
        key = str(map_row.get("shop_key") or "").strip()
        return catalog_by_key.get(key) or catalog_by_url.get(normalise_url_path(map_row.get("website")))

    active_missing_from_map: List[Dict[str, Any]] = []
    for row in active_catalog:
        match = master_match(row)
        if match and str(match.get("status") or "open").strip().lower() != "closed":
            continue
        item: Dict[str, Any] = dict(row)
        if match:
            item["map_shop_key"] = str(match.get("shop_key") or "").strip()
            item["map_status"] = str(match.get("status") or "closed").strip().lower()
        active_missing_from_map.append(item)

    open_map_not_active: List[Dict[str, Any]] = []
    for row in open_map:
        match = catalog_match(row)
        if (
            match
            and parse_csv_bool(match.get("show_in_admin"), default=True)
            and not parse_csv_bool(match.get("is_closed"), default=False)
        ):
            continue
        item: Dict[str, Any] = dict(row)
        item["map_city"] = str(row.get("city") or "").strip()
        if match:
            item["catalog_shop_url"] = match.get("shop_url", "")
            item["catalog_name"] = match.get("name", "")
            item["catalog_city"] = match.get("city", "")
            item["catalog_show_in_admin"] = parse_csv_bool(match.get("show_in_admin"), default=True)
            item["catalog_is_closed"] = parse_csv_bool(match.get("is_closed"), default=False)
        open_map_not_active.append(item)

    closed_map_rows = [{**row, "map_city": str(row.get("city") or "").strip()} for row in closed_map]

    return {
        "active_catalog": active_catalog,
        "closed_catalog": closed_catalog,
        "open_map": open_map,
        "closed_map": closed_map_rows,
        "active_missing_from_map": active_missing_from_map,
        "open_map_not_active": open_map_not_active,
    }


def sync_catalog_shop_to_db(
    conn: sqlite3.Connection,
    row: Dict[str, str],
) -> None:
    """Apply catalog visibility/closure flags to the DB copy of a shop."""
    conn.execute(
        """
        UPDATE shops
        SET show_in_admin = ?,
            is_closed = ?,
            updated_at = ?
        WHERE name = ? AND city = ?;
        """,
        (
            1 if parse_csv_bool(row.get("show_in_admin"), default=True) else 0,
            1 if parse_csv_bool(row.get("is_closed"), default=False) else 0,
            utc_now_iso(),
            (row.get("name") or "").strip(),
            (row.get("city") or "").strip(),
        ),
    )


def upsert_catalog_shop_to_db(
    conn: sqlite3.Connection,
    row: Dict[str, str],
) -> int:
    """Create or update the DB copy of a catalog shop."""
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO shops(name, city, shop_url, show_in_admin, is_closed, created_at, updated_at)
        VALUES(?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name, city) DO UPDATE SET
            shop_url = excluded.shop_url,
            show_in_admin = excluded.show_in_admin,
            is_closed = excluded.is_closed,
            updated_at = excluded.updated_at;
        """,
        (
            (row.get("name") or "").strip(),
            (row.get("city") or "").strip(),
            (row.get("shop_url") or "").strip(),
            1 if parse_csv_bool(row.get("show_in_admin"), default=True) else 0,
            1 if parse_csv_bool(row.get("is_closed"), default=False) else 0,
            now,
            now,
        ),
    )
    saved = conn.execute(
        "SELECT id FROM shops WHERE name = ? AND city = ?;",
        (
            (row.get("name") or "").strip(),
            (row.get("city") or "").strip(),
        ),
    ).fetchone()
    if not saved:
        raise sqlite3.IntegrityError("catalog shop was not saved")
    return int(saved["id"])


def ensure_manual_menu_record(
    conn: sqlite3.Connection,
    shop_id: int,
    source_page_url: str,
) -> bool:
    """Make a catalog shop immediately editable when no scraped menu exists."""
    existing = conn.execute(
        "SELECT id FROM menus WHERE shop_id = ?;",
        (shop_id,),
    ).fetchone()
    if existing:
        return False
    conn.execute(
        """
        INSERT INTO menus(
            shop_id, fetched_at_utc, source_page_url, image_url,
            local_path, sha256, bytes, status, error
        )
        VALUES(?, ?, ?, '', '', '', 0, 'new', '');
        """,
        (shop_id, utc_now_iso(), (source_page_url or "").strip()),
    )
    return True


def sync_matching_map_rows_closed(
    location_tables: Dict[str, Tuple[List[str], List[Dict[str, str]]]],
    shop_url: str,
    is_closed: bool,
) -> List[str]:
    """Mirror a catalog closure change to matching map rows and return touched cities."""
    target = normalise_url_path(shop_url)
    touched: List[str] = []
    for city, (fieldnames, rows) in location_tables.items():
        ensure_field(fieldnames, rows, "Closed", "n")
        changed = False
        for row in rows:
            if normalise_url_path(row.get("website")) == target:
                row["Closed"] = csv_bool(is_closed, style="yn")
                changed = True
        if changed:
            touched.append(city)
    return touched


def backfill_location_shop_keys(
    catalog_rows: List[Dict[str, str]],
    location_tables: Dict[str, Tuple[List[str], List[Dict[str, str]]]],
) -> int:
    """Fill missing map shop_key values wherever the catalog URL gives a safe match."""
    catalog_by_url = {
        normalise_url_path(row.get("shop_url")): row
        for row in catalog_rows
        if normalise_url_path(row.get("shop_url"))
    }
    changed = 0
    for _city, (fieldnames, rows) in location_tables.items():
        ensure_field(fieldnames, rows, "shop_key", "")
        for row in rows:
            if (row.get("shop_key") or "").strip():
                continue
            catalog_row = catalog_by_url.get(normalise_url_path(row.get("website")))
            if not catalog_row:
                continue
            row["shop_key"] = derive_shop_key(
                catalog_row.get("name", ""),
                catalog_row.get("city", ""),
                catalog_row.get("shop_url", ""),
            )
            changed += 1
    return changed


def find_row_by_url(rows: List[Dict[str, str]], field: str, url: str) -> Optional[Dict[str, str]]:
    """Find one CSV row by its URL-path identity."""
    target = normalise_url_path(url)
    for row in rows:
        if normalise_url_path(row.get(field)) == target:
            return row
    return None


def _home_source_token(value: Any) -> str:
    """Return the compact identity token used to reject mismatched menu sources."""
    decoded = unquote(str(value or ""))
    decoded = decoded.lower().removeprefix("cs-").replace("&", "and")
    return re.sub(r"[^a-z0-9]+", "", decoded)


def _home_menu_file_token(image_url: Any) -> str:
    """The menu image's own file name as a token, leaving out the folder it sits in.

    coffeeshopmenus.org keeps a successor's menus in the old shop's folder (Tyson 2.0's
    are under Softland/), so only a file named after a closed shop marks its old menu."""
    path = str(image_url or "").split("?", 1)[0].split("#", 1)[0]
    return _home_source_token(path.rsplit("/", 1)[-1])


def _home_unavailable_shop_ids(shops: List[Dict[str, Any]]) -> set:
    """Share publication exclusions between current and historical averages."""
    unavailable_statuses = {"closed", "archived", "archive", "previous", "old", "error", "failed"}
    closed_tokens = {
        token
        for shop in shops
        if int(shop.get("is_closed") or 0) == 1
        for token in (
            _home_source_token(shop.get("name")),
            _home_source_token(str(shop.get("shop_key") or "").removeprefix("cs-")),
        )
        if len(token) >= 5
    }

    def source_conflicts(shop: Dict[str, Any]) -> bool:
        source = _home_menu_file_token(shop.get("image_url"))
        if not source:
            return False
        own_tokens = {
            token
            for token in (
                _home_source_token(shop.get("name")),
                _home_source_token(str(shop.get("shop_key") or "").removeprefix("cs-")),
            )
            if len(token) >= 5
        }
        return any(token not in own_tokens and token in source for token in closed_tokens)

    return {
        str(shop.get("shop_id") or "")
        for shop in shops
        if (
            int(shop.get("is_closed") or 0) == 1
            or int(shop.get("show_in_admin") or 0) == 0
            or str(shop.get("menu_status") or "").strip().lower() in unavailable_statuses
            or source_conflicts(shop)
        )
    }


def _home_summary(
    shops: List[Dict[str, Any]],
    offerings: List[Dict[str, Any]],
    exported_at_utc: str,
    amsterdam_mapped_shops: Optional[int] = None,
) -> Dict[str, Any]:
    """Build the small, internally consistent payload used by the public homepage."""
    unavailable_shop_ids = _home_unavailable_shop_ids(shops)
    browsable = [
        row
        for row in offerings
        if str(row.get("shop_id") or "") not in unavailable_shop_ids
    ]

    def normalise_name(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "").strip().lower())

    def strain_rows(rows: List[Dict[str, Any]], compared_only: bool = True) -> List[Dict[str, Any]]:
        """One row per strain. With compared_only (what visitors see) likely
        typos and old menus do not set the average; without it, every price
        counts, matching the recorded price history."""
        grouped: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            name = str(row.get("strain_name_normalised") or row.get("strain_name") or "").strip()
            try:
                price = float(row.get("price_amount"))
            except (TypeError, ValueError):
                continue
            if not name or price <= 0:
                continue
            key = normalise_name(name)
            group = grouped.setdefault(
                key,
                {
                    "name": name,
                    "prices": [],
                    "shop_ids": set(),
                },
            )
            # Every shop counts towards how widely a strain is listed, but only
            # compared prices set its average, matching the strain pages in
            # Menus & prices.
            if not compared_only or price_checks.is_comparable(row):
                group["prices"].append(price)
            if row.get("shop_id") is not None:
                group["shop_ids"].add(str(row["shop_id"]))

        output: List[Dict[str, Any]] = []
        for group in grouped.values():
            prices = group["prices"]
            output.append(
                {
                    "name": group["name"],
                    "shop_count": len(group["shop_ids"]),
                    "average_price": round(sum(prices) / len(prices), 2) if prices else None,
                }
            )
        return output

    def listing_prices(rows: List[Dict[str, Any]]) -> List[float]:
        prices = []
        for row in rows:
            if not price_checks.is_comparable(row):
                continue  # likely typo or old menu; see price_checks.py
            try:
                price = float(row.get("price_amount"))
            except (TypeError, ValueError):
                continue
            if price > 0:
                prices.append(price)
        return prices

    def median(values: List[float]) -> Optional[float]:
        if not values:
            return None
        ordered = sorted(values)
        middle = len(ordered) // 2
        value = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
        return round(value, 2)

    def scope_summary(rows: List[Dict[str, Any]], source_shop_count: int) -> Dict[str, Any]:
        # average_strain_price is the price history's "current" point, which is
        # built from every recorded price; changing its basis would put a false
        # jump in the chart. The homepage shows the median instead.
        rows_by_strain = strain_rows(rows, compared_only=False)
        averages = [row["average_price"] for row in rows_by_strain if row["average_price"] is not None]
        # Cali imports cost about twice as much, so they get their own typical price.
        regular = listing_prices([row for row in rows if int(row.get("is_cali") or 0) != 1])
        cali = listing_prices([row for row in rows if int(row.get("is_cali") or 0) == 1])
        compared = regular or cali
        return {
            "source_shop_records": source_shop_count,
            "active_shops": len({str(row.get("shop_id")) for row in rows if row.get("shop_id") is not None}),
            "active_listings": len(rows),
            "active_strains": len(rows_by_strain),
            "average_strain_price": round(sum(averages) / len(averages), 2) if averages else None,
            # The homepage headline: what a typical menu listing costs.
            "median_listing_price": median(compared),
            "median_listing_count": len(compared),
            "median_cali_price": median(cali) if regular and cali else None,
            "median_cali_count": len(cali) if regular else 0,
        }

    amsterdam_rows = [
        row for row in browsable if normalise_name(row.get("shop_city")) == "amsterdam"
    ]
    amsterdam_source_shops = sum(
        1
        for shop in shops
        if normalise_name(shop.get("city")) == "amsterdam"
        and int(shop.get("show_in_admin") or 0) == 1
    )
    amsterdam_raw_listing_count = sum(
        1
        for row in offerings
        if normalise_name(row.get("shop_city")) == "amsterdam"
    )

    network_strains = strain_rows(browsable)
    common_strains = sorted(
        network_strains,
        key=lambda row: (-int(row["shop_count"]), str(row["name"]).lower()),
    )[:5]
    rare_pool = sorted(
        (row for row in network_strains if int(row["shop_count"]) in {2, 3}),
        key=lambda row: str(row["name"]).lower(),
    )

    city_rows: Dict[str, List[Dict[str, Any]]] = {}
    for row in browsable:
        city = str(row.get("shop_city") or "").strip()
        if city:
            city_rows.setdefault(city, []).append(row)
    location_summaries = []
    for city, rows in city_rows.items():
        summary = scope_summary(rows, source_shop_count=0)
        location_summaries.append(
            {
                "name": city,
                "map_location": {
                    "amsterdam": "amsterdamLoc.csv",
                    "alkmaar": "Alkmaar.csv",
                    "den haag": "denHaag.csv",
                    "haarlem": "Haarlem.csv",
                    "maastricht": "Maastricht.csv",
                    "rotterdam": "Rotterdam.csv",
                    "tilburg": "Tilburg.csv",
                    "utrecht": "utrechtLoc.csv",
                }.get(normalise_name(city), ""),
                "active_shops": summary["active_shops"],
                "active_listings": summary["active_listings"],
                "active_strains": summary["active_strains"],
                "average_strain_price": summary["average_strain_price"],
                "median_listing_price": summary["median_listing_price"],
                "median_cali_price": summary["median_cali_price"],
            }
        )
    location_summaries.sort(key=lambda row: (-int(row["active_listings"]), str(row["name"]).lower()))

    latest_values = [
        str(
            row.get("menu_changed_at_utc")
            or row.get("menu_checked_at_utc")
            or row.get("last_seen_at_utc")
            or row.get("updated_at")
            or ""
        )
        for row in browsable
    ]
    latest_menu_signal = max((value for value in latest_values if value), default="")

    network = scope_summary(browsable, source_shop_count=len(shops))
    network["excluded_listings"] = max(0, len(offerings) - len(browsable))
    amsterdam = scope_summary(amsterdam_rows, source_shop_count=amsterdam_source_shops)
    if amsterdam_mapped_shops is not None:
        amsterdam["mapped_shops"] = max(0, int(amsterdam_mapped_shops))
    amsterdam["excluded_listings"] = max(0, amsterdam_raw_listing_count - len(amsterdam_rows))

    return {
        "version": 1,
        "exported_at_utc": exported_at_utc,
        "latest_menu_signal_utc": latest_menu_signal,
        "definitions": {
            "median_listing_price": "The middle per-gram price across the compared non-Cali listings in that scope (likely typos and menus over a year old are left out).",
            "median_cali_price": "The same for Cali listings, which are priced apart.",
            "median_listing_count": "How many listings that median is taken from.",
            "active_shop": "An open, visible shop with at least one current menu listing.",
            "active_listing": "One current strain-and-price row from an active shop.",
            "source_shop_record": "A visible shop record before menu-status and source-conflict exclusions.",
        },
        "amsterdam": amsterdam,
        "network": network,
        "top_strains": common_strains,
        "rare_strain_count": len(rare_pool),
        # The whole pool: the homepage picks five at random, so a cut here
        # would only ever show the start of the alphabet.
        "rare_strains": rare_pool,
        "locations": location_summaries,
    }


def count_open_map_coffeeshops(path: str) -> Optional[int]:
    """Count open coffeeshop markers, or return None when the CSV is unavailable."""
    if not os.path.exists(path):
        return None
    try:
        _fields, rows = read_csv_rows(path, encoding="latin-1")
    except (OSError, UnicodeError, csv.Error):
        return None
    return sum(
        1
        for row in rows
        if parse_csv_bool(row.get("Coffeeshop"), default=False)
        and not parse_csv_bool(row.get("Closed"), default=False)
    )


def build_public_search_index(
    shops: List[Dict[str, Any]],
    strain_index: List[Dict[str, Any]],
    active_offerings: List[Dict[str, Any]],
    exported_at_utc: str,
) -> Dict[str, Any]:
    """Build the compact cross-site search catalogue used by the homepage."""
    unavailable_statuses = {"closed", "archived", "archive", "previous", "old", "error", "failed"}
    closed_tokens = {
        token
        for row in shops
        if int(row.get("is_closed") or 0) == 1
        for token in (
            _home_source_token(row.get("name")),
            _home_source_token(str(row.get("shop_key") or "").removeprefix("cs-")),
        )
        if len(token) >= 5
    }

    def source_conflicts(row: Dict[str, Any]) -> bool:
        source = _home_menu_file_token(row.get("image_url"))
        if not source:
            return False
        own_tokens = {
            token
            for token in (
                _home_source_token(row.get("name")),
                _home_source_token(str(row.get("shop_key") or "").removeprefix("cs-")),
            )
            if len(token) >= 5
        }
        return any(token not in own_tokens and token in source for token in closed_tokens)

    def is_browsable_shop(row: Dict[str, Any]) -> bool:
        return (
            int(row.get("show_in_admin", 1) or 0) == 1
            and int(row.get("is_closed", 0) or 0) == 0
            and str(row.get("menu_status") or "").strip().lower() not in unavailable_statuses
            and not source_conflicts(row)
        )

    searchable_shops = [row for row in shops if is_browsable_shop(row)]
    searchable_shop_ids = {int(row["shop_id"]) for row in searchable_shops}
    current_offerings = [
        row
        for row in active_offerings
        if int(row.get("shop_id") or 0) in searchable_shop_ids
        and str(row.get("menu_status") or "").strip().lower() not in unavailable_statuses
    ]

    strain_shop_counts: Dict[str, set[int]] = {}
    strain_labels: Dict[str, str] = {}
    for row in current_offerings:
        key = str(row.get("strain_name_normalised") or row.get("strain_name") or "").strip()
        if not key:
            continue
        strain_labels.setdefault(key, str(row.get("strain_name") or key).strip())
        strain_shop_counts.setdefault(key, set()).add(int(row["shop_id"]))

    # Preserve strains that currently have an index entry even if their listing
    # count is temporarily zero during a menu refresh.
    for row in strain_index:
        key = str(row.get("strain_name_normalised") or "").strip()
        if not key:
            continue
        strain_labels.setdefault(key, str(row.get("strain_name_display") or key).strip())
        strain_shop_counts.setdefault(
            key,
            {
                int(shop.get("shop_id") or 0)
                for shop in row.get("shops", [])
                if int(shop.get("shop_id") or 0) in searchable_shop_ids
                and str(shop.get("menu_status") or "").strip().lower() not in unavailable_statuses
            },
        )

    grower_stats: Dict[str, Dict[str, Any]] = {}
    for row in current_offerings:
        name = str(row.get("grower") or "").strip()
        if not name:
            continue
        key = name.casefold()
        entry = grower_stats.setdefault(key, {"name": name, "shops": set(), "strains": set()})
        entry["shops"].add(int(row["shop_id"]))
        strain_key = str(row.get("strain_name_normalised") or row.get("strain_name") or "").strip()
        if strain_key:
            entry["strains"].add(strain_key)

    city_counts: Dict[str, Dict[str, Any]] = {}
    for row in searchable_shops:
        city = str(row.get("city") or "").strip()
        if not city:
            continue
        key = city.casefold()
        entry = city_counts.setdefault(key, {"name": city, "shops": set()})
        entry["shops"].add(int(row["shop_id"]))

    return {
        "version": 1,
        "exported_at_utc": exported_at_utc,
        "shops": [
            {
                "name": str(row.get("name") or "").strip(),
                "city": str(row.get("city") or "").strip(),
                "shop_id": int(row["shop_id"]),
                "shop_key": str(row.get("shop_key") or "").strip(),
            }
            for row in sorted(
                searchable_shops,
                key=lambda item: (str(item.get("name") or "").casefold(), str(item.get("city") or "").casefold()),
            )
        ],
        "strains": [
            {"name": strain_labels[key], "shop_count": len(strain_shop_counts[key])}
            for key in sorted(strain_labels, key=lambda item: strain_labels[item].casefold())
        ],
        "growers": [
            {
                "name": row["name"],
                "shop_count": len(row["shops"]),
                "strain_count": len(row["strains"]),
            }
            for row in sorted(grower_stats.values(), key=lambda item: item["name"].casefold())
        ],
        "cities": [
            {"name": row["name"], "shop_count": len(row["shops"])}
            for row in sorted(city_counts.values(), key=lambda item: item["name"].casefold())
        ],
        "intents": [
            {"name": "Legal weed", "kind": "legal", "aliases": ["legal cannabis", "state weed", "regulated weed"]}
        ],
    }


def export_json_snapshot(conn: sqlite3.Connection, out_dir: str) -> Dict[str, Any]:
    """Export DB snapshots as JSON files for static clients.

    Files written:
    - shops.json
    - shop_lookup.json
    - strains.json
    - active_offerings.json
    - menu_entries.json
    - strain_index.json
    - search_index.json
    - home_summary.json
    - price_history.json
    - price_history_shops.json
    - manifest.json
    """
    os.makedirs(out_dir, exist_ok=True)
    exported_at_utc = utc_now_iso()

    shop_rows = conn.execute(
        """
        SELECT s.id AS shop_id,
               s.name,
               s.city,
               s.shop_url,
               COALESCE(s.show_in_admin, 1) AS show_in_admin,
               COALESCE(s.is_closed, 0) AS is_closed,
               s.created_at,
               s.updated_at,
               COALESCE(s.address, '') AS address,
               COALESCE(m.source_menu_date, '') AS source_menu_date,
               COALESCE(m.status, '') AS menu_status,
               COALESCE(m.fetched_at_utc, '') AS fetched_at_utc,
               COALESCE(m.image_url, '') AS image_url,
               COALESCE(m.sha256, '') AS menu_sha256,
               COALESCE(m.bytes, 0) AS menu_bytes
        FROM shops s
        LEFT JOIN menus m ON m.shop_id = s.id
        ORDER BY s.city, s.name;
        """
    ).fetchall()

    shop_key_by_id: Dict[int, str] = {}
    used_keys: Dict[str, int] = {}
    shops: List[Dict[str, Any]] = []

    for r in shop_rows:
        sid = int(r["shop_id"])
        base_key = derive_shop_key(r["name"], r["city"], r["shop_url"])
        key = base_key
        n = 2
        while key in used_keys and used_keys[key] != sid:
            key = f"{base_key}-{n}"
            n += 1
        used_keys[key] = sid
        shop_key_by_id[sid] = key

        shops.append(
            {
                "shop_id": sid,
                "shop_key": key,
                "name": r["name"],
                "city": r["city"],
                "shop_url": r["shop_url"],
                "show_in_admin": int(r["show_in_admin"] or 0),
                "is_closed": int(r["is_closed"] or 0),
                "address": r["address"] or "",
                "source_menu_date": r["source_menu_date"] or "",
                "menu_status": r["menu_status"],
                "fetched_at_utc": r["fetched_at_utc"],
                "image_url": r["image_url"],
                "menu_sha256": r["menu_sha256"],
                "menu_bytes": int(r["menu_bytes"] or 0),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )

    strains = [
        {
            "strain_id": int(r["strain_id"]),
            "name_display": r["name_display"],
            "name_normalised": r["name_normalised"],
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            """
            SELECT DISTINCT
                   st.id AS strain_id,
                   st.name_display,
                   st.name_normalised,
                   st.created_at
            FROM strains st
            JOIN shop_offerings so ON so.strain_id = st.id
            JOIN shops s ON s.id = so.shop_id
            WHERE so.status = 'active'
              AND COALESCE(s.show_in_admin, 1) = 1
              AND COALESCE(s.is_closed, 0) = 0
            ORDER BY st.name_display;
            """
        ).fetchall()
    ]

    active_offerings_rows = conn.execute(
        """
        SELECT so.shop_id,
               s.name AS shop_name,
               s.city AS shop_city,
               st.id AS strain_id,
               st.name_display AS strain_name,
               st.name_normalised AS strain_name_normalised,
               so.base_type,
               so.is_cali,
               so.is_legal,
               so.grower,
               so.price_currency,
               so.price_amount,
               so.price_unit,
               so.package_price_amount,
               so.package_weight_g,
               so.notes,
               COALESCE(m.source_menu_date, '') AS source_menu_date,
               COALESCE(mh_new.menu_changed_at_utc, '') AS menu_changed_at_utc,
               COALESCE(m.fetched_at_utc, '') AS menu_checked_at_utc,
               COALESCE(m.status, '') AS menu_status,
               so.last_seen_at_utc,
               so.updated_at
        FROM shop_offerings so
        JOIN shops s ON s.id = so.shop_id
        JOIN strains st ON st.id = so.strain_id
        LEFT JOIN menus m ON m.shop_id = so.shop_id
        LEFT JOIN (
            SELECT shop_id, MAX(fetched_at_utc) AS menu_changed_at_utc
            FROM menu_history
            WHERE event_type = 'new_menu'
            GROUP BY shop_id
        ) mh_new ON mh_new.shop_id = so.shop_id
        WHERE so.status = 'active'
          AND COALESCE(s.show_in_admin, 1) = 1
          AND COALESCE(s.is_closed, 0) = 0
        ORDER BY st.name_display, s.city, s.name;
        """
    ).fetchall()

    active_offerings: List[Dict[str, Any]] = []
    strain_index_map: Dict[str, Dict[str, Any]] = {}

    for r in active_offerings_rows:
        sid = int(r["shop_id"])
        item = {
            "shop_id": sid,
            "shop_key": shop_key_by_id.get(sid, ""),
            "shop_name": r["shop_name"],
            "shop_city": r["shop_city"],
            "strain_id": int(r["strain_id"]),
            "strain_name": r["strain_name"],
            "strain_name_normalised": r["strain_name_normalised"],
            "base_type": r["base_type"],
            "is_cali": int(r["is_cali"] or 0),
            "is_legal": int(r["is_legal"] or 0),
            "grower": r["grower"] or "",
            "price_currency": r["price_currency"],
            "price_amount": float(r["price_amount"]),
            "price_unit": r["price_unit"],
            "package_price_amount": float(r["package_price_amount"] or r["price_amount"]),
            "package_weight_g": float(r["package_weight_g"] or 1),
            "notes": r["notes"] or "",
            "source_menu_date": r["source_menu_date"] or "",
            "old_menu": 1 if price_checks.is_old_menu(r["source_menu_date"], exported_at_utc) else 0,
            "menu_changed_at_utc": r["menu_changed_at_utc"] or "",
            "menu_checked_at_utc": r["menu_checked_at_utc"] or "",
            "menu_status": r["menu_status"] or "",
            "last_seen_at_utc": r["last_seen_at_utc"],
            "updated_at": r["updated_at"],
        }
        active_offerings.append(item)

        skey = item["strain_name_normalised"]
        if skey not in strain_index_map:
            strain_index_map[skey] = {
                "strain_name_normalised": skey,
                "strain_name_display": item["strain_name"],
                "shops": [],
            }
        strain_index_map[skey]["shops"].append(
            {
                "shop_id": item["shop_id"],
                "shop_key": item["shop_key"],
                "shop_name": item["shop_name"],
                "shop_city": item["shop_city"],
                "source_menu_date": item["source_menu_date"],
                "menu_changed_at_utc": item["menu_changed_at_utc"],
                "menu_checked_at_utc": item["menu_checked_at_utc"],
                "menu_status": item["menu_status"],
            }
        )

    menu_entries = [
        {
            "entry_id": int(r["entry_id"]),
            "shop_id": int(r["shop_id"]),
            "shop_key": shop_key_by_id.get(int(r["shop_id"]), ""),
            "strain_id": int(r["strain_id"]),
            "strain_name": r["strain_name"],
            "strain_name_normalised": r["strain_name_normalised"],
            "base_type": r["base_type"],
            "is_cali": int(r["is_cali"] or 0),
            "is_legal": int(r["is_legal"] or 0),
            "grower": r["grower"] or "",
            "price_currency": r["price_currency"],
            "price_amount": float(r["price_amount"]),
            "price_unit": r["price_unit"],
            "package_price_amount": float(r["package_price_amount"] or r["price_amount"]),
            "package_weight_g": float(r["package_weight_g"] or 1),
            "notes": r["notes"] or "",
            "source_menu_date": r["source_menu_date"] or "",
            "old_menu": 1 if price_checks.is_old_menu(r["source_menu_date"], exported_at_utc) else 0,
            "menu_changed_at_utc": r["menu_changed_at_utc"] or "",
            "menu_checked_at_utc": r["menu_checked_at_utc"] or "",
            "menu_status": r["menu_status"] or "",
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            """
            SELECT me.id AS entry_id,
                   me.shop_id,
                   me.strain_id,
                   st.name_display AS strain_name,
                   st.name_normalised AS strain_name_normalised,
                   me.base_type,
                   me.is_cali,
                   me.is_legal,
                   me.grower,
                   me.price_currency,
                   me.price_amount,
                   me.price_unit,
                   me.package_price_amount,
                   me.package_weight_g,
                   me.notes,
                   COALESCE(m.source_menu_date, '') AS source_menu_date,
                   COALESCE(mh_new.menu_changed_at_utc, '') AS menu_changed_at_utc,
                   COALESCE(m.fetched_at_utc, '') AS menu_checked_at_utc,
                   COALESCE(m.status, '') AS menu_status,
                   me.created_at
            FROM menu_entries me
            JOIN strains st ON st.id = me.strain_id
            JOIN shops s ON s.id = me.shop_id
            LEFT JOIN menus m ON m.shop_id = me.shop_id
            LEFT JOIN (
                SELECT shop_id, MAX(fetched_at_utc) AS menu_changed_at_utc
                FROM menu_history
                WHERE event_type = 'new_menu'
                GROUP BY shop_id
            ) mh_new ON mh_new.shop_id = me.shop_id
            WHERE COALESCE(s.show_in_admin, 1) = 1
              AND COALESCE(s.is_closed, 0) = 0
            ORDER BY me.shop_id, st.name_display;
            """
        ).fetchall()
    ]

    shop_lookup = {
        s["shop_key"]: {
            "shop_id": s["shop_id"],
            "name": s["name"],
            "city": s["city"],
            "shop_url": s["shop_url"],
            "show_in_admin": s["show_in_admin"],
            "is_closed": s["is_closed"],
        }
        for s in shops
    }

    strain_index = list(strain_index_map.values())
    strain_index.sort(key=lambda x: x["strain_name_normalised"])

    search_index = build_public_search_index(shops, strain_index, active_offerings, exported_at_utc)

    site_updates = [
        {
            "id": int(r["id"]),
            "title": r["title"],
            "body": r["body"],
            "category": r["category"],
            "link_url": r["link_url"],
            "link_label": r["link_label"],
            "published_at_utc": r["published_at_utc"],
        }
        for r in conn.execute(
            """
            SELECT id, title, body, category, link_url, link_label, published_at_utc
            FROM site_updates
            WHERE is_published = 1
            ORDER BY published_at_utc DESC, id DESC
            LIMIT 20;
            """
        ).fetchall()
    ]

    # Flag likely price typos once, so the map, menus, generated pages and
    # homepage all make the same decision. Confirmed prices are never flagged.
    for item, reasons in zip(active_offerings, price_checks.check_prices(active_offerings, load_price_confirmations(conn))):
        item["price_check"] = ",".join(reasons)
    price_check_count = sum(1 for item in active_offerings if item["price_check"])
    old_menu_count = sum(1 for item in active_offerings if item["old_menu"])

    json_dump(os.path.join(out_dir, "shops.json"), shops, compact=True)
    json_dump(os.path.join(out_dir, "shop_lookup.json"), shop_lookup, compact=True)
    json_dump(os.path.join(out_dir, "strains.json"), strains, compact=True)
    json_dump(os.path.join(out_dir, "active_offerings.json"), active_offerings, compact=True)
    json_dump(os.path.join(out_dir, "menu_entries.json"), menu_entries, compact=True)
    json_dump(os.path.join(out_dir, "strain_index.json"), strain_index, compact=True)
    json_dump(os.path.join(out_dir, "search_index.json"), search_index, compact=True)
    json_dump(os.path.join(out_dir, "updates.json"), site_updates)
    mapped_amsterdam_shops = count_open_map_coffeeshops(
        os.path.join(out_dir, "locations", DEFAULT_LOCATION_FILES["Amsterdam"])
    )
    home_summary = _home_summary(
        shops,
        active_offerings,
        exported_at_utc,
        amsterdam_mapped_shops=mapped_amsterdam_shops,
    )
    json_dump(os.path.join(out_dir, "home_summary.json"), home_summary)
    price_history = build_price_history(
        conn, shops, active_offerings, exported_at_utc,
        excluded_shop_ids=_home_unavailable_shop_ids(shops),
        benchmark_shop_ids=load_price_benchmark(conn, out_dir),
        extra_shop_ids=[shop["shop_id"] for shop in shops],
    )
    # Keep the usual homepage download small; personalised benchmarks fetch the
    # individual shop histories separately when the visitor chooses to use them.
    benchmark_ids = {shop["shop_id"] for shop in price_history["benchmark"]["shops"]}
    individual_series = [row for row in price_history["series"] if row["kind"] == "shop"]
    shops_by_id = {shop["shop_id"]: shop for shop in shops}
    json_dump(os.path.join(out_dir, "price_history_shops.json"), {
        "version": 1, "exported_at_utc": exported_at_utc,
        "currency": "€", "unit": "g", "date_basis": "recorded_observation",
        "shops": [{"shop_id": row["shop_id"], "name": row["name"],
                   "city": shops_by_id.get(row["shop_id"], {}).get("city", ""),
                   "points": row["points"]} for row in individual_series],
    }, compact=True)
    price_history["series"] = [row for row in price_history["series"]
                               if row["kind"] != "shop" or row["shop_id"] in benchmark_ids]
    json_dump(os.path.join(out_dir, "price_history.json"), price_history, compact=True)

    manifest = {
        "exported_at_utc": exported_at_utc,
        "counts": {
            "shops": len(shops),
            "strains": len(strains),
            "active_offerings": len(active_offerings),
            "menu_entries": len(menu_entries),
            "strain_index": len(strain_index),
            "site_updates": len(site_updates),
            "search_shops": len(search_index["shops"]),
            "search_strains": len(search_index["strains"]),
            "search_growers": len(search_index["growers"]),
            "search_cities": len(search_index["cities"]),
            "home_active_shops": home_summary["network"]["active_shops"],
            "home_active_listings": home_summary["network"]["active_listings"],
            "price_checks": price_check_count,
            "old_menu_listings": old_menu_count,
        },
        "files": [
            "shops.json",
            "shop_lookup.json",
            "strains.json",
            "active_offerings.json",
            "menu_entries.json",
            "strain_index.json",
            "search_index.json",
            "updates.json",
            "home_summary.json",
            "price_history.json",
            "price_history_shops.json",
        ],
        "linking": {
            "shop_key_note": "Use shops.shop_key as the stable CSV link key.",
            "recommended_csv_column": "shop_key",
        },
    }
    json_dump(os.path.join(out_dir, "manifest.json"), manifest)
    # Keep the crawlable pages and sitemap in step with every export, including
    # the automatic ones after menu edits and scrapes.
    return {**manifest, "static_pages": build_static_pages_after_export(out_dir)}


def load_price_confirmations(conn: sqlite3.Connection) -> List[price_checks.ConfirmationKey]:
    """Prices confirmed as correct in the admin (see the Price checks page)."""
    try:
        rows = conn.execute(
            "SELECT shop_id, strain_id, package_weight_g, is_legal, price_amount FROM price_confirmations;"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [price_checks.confirmation_key(dict(row), float(row["price_amount"])) for row in rows]


def build_static_pages_after_export(out_dir: str) -> str:
    """Regenerate the crawlable city/shop/strain pages beside the website files.

    Only runs when the export went to the website's own database/ folder, so a
    test or scratch export never writes pages elsewhere. Failures are reported
    rather than raised: the JSON export itself has already succeeded.
    """
    site_root = os.path.dirname(os.path.abspath(out_dir))
    if os.path.basename(os.path.abspath(out_dir)) != "database" or not os.path.exists(os.path.join(site_root, "index.html")):
        return "Static pages skipped (export folder is not the website's database/ folder)."
    try:
        import importlib
        import build_static_pages
        # The admin app runs for days; reload so pages always come from the builder on disk,
        # not the copy loaded at start-up (a stale copy once skipped the release list).
        build_static_pages = importlib.reload(build_static_pages)
        counts = build_static_pages.build(Path(site_root))
    except Exception as exc:  # pragma: no cover - reported to the admin instead
        return f"Static pages were not rebuilt: {exc}"
    return (f"Static pages rebuilt: {counts['cities']} cities, {counts['shops']} shops, "
            f"{counts['strains']} strains; sitemap has {counts['sitemap_urls']} URLs.")


# -----------------------------------------------------------------------------
# Readable dates for admin pages
# -----------------------------------------------------------------------------

def parse_iso_date(value: Any) -> Optional[Any]:
    """The calendar date in '2026-10-14' or '2026-10-14T09:22:10+00:00'; None when blank or invalid."""
    text = str(value or "").strip()[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def nice_date(value: Any) -> str:
    """'14 Oct 2026' for a date or ISO timestamp, 'Unknown' when missing."""
    parsed = value if hasattr(value, "strftime") else parse_iso_date(value)
    return f"{parsed.day} {parsed.strftime('%b %Y')}" if parsed else "Unknown"


def menu_age(days: Optional[int]) -> str:
    """'3 days', '5 weeks', '13 months', '2 years'."""
    if days is None:
        return "–"
    if days < 14:
        return f"{days} day{'' if days == 1 else 's'}"
    if days < 60:
        return f"{days // 7} weeks"
    if days < 730:
        return f"{days // 30} months"
    return f"{days // 365} years"


# -----------------------------------------------------------------------------
# Publishing to budfinder.org (runs scripts/upload_site.py in the background)
# -----------------------------------------------------------------------------

PUBLISH_LOG = "publish.log"   # beside index.html; the server refuses .log files
PUBLISH_PID = ".publish.pid"
_PUBLISH_PROCESSES: Dict[str, subprocess.Popen] = {}


def _upload_site_module(base_dir: str):
    scripts = os.path.join(base_dir, "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import upload_site
    return upload_site


def _site_url(base_dir: str) -> str:
    import configparser
    parser = configparser.ConfigParser()
    parser.read(os.path.join(base_dir, "upload_settings.ini"), encoding="utf-8")
    return (parser.get("site", "url", fallback="") or "https://budfinder.org").strip().rstrip("/")


def publish_running(base_dir: str) -> bool:
    process = _PUBLISH_PROCESSES.get(base_dir)
    if process is not None:
        return process.poll() is None
    # Started before an automatic restart: fall back to the process id it left behind.
    try:
        pid = int(Path(base_dir, PUBLISH_PID).read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def publish_log(base_dir: str, lines: int = 80) -> List[str]:
    try:
        text = Path(base_dir, PUBLISH_LOG).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


def last_publish_outcome(base_dir: str) -> Dict[str, str]:
    """What the most recent publish ended with, read from its log."""
    path = Path(base_dir, PUBLISH_LOG)
    log = publish_log(base_dir, 400)
    if not log:
        return {}
    when = datetime.fromtimestamp(path.stat().st_mtime).strftime("%d %b %Y, %H:%M")
    if publish_running(base_dir):
        return {"state": "running", "when": when, "text": "Publishing now…"}
    if any(line.startswith("Done:") for line in log):
        return {"state": "good", "when": when, "text": "Published; the live site matched."}
    if any("already up to date" in line for line in log):
        return {"state": "good", "when": when, "text": "Nothing needed publishing."}
    return {"state": "bad", "when": when, "text": "The last publish didn't finish; see its log."}


def publish_status(base_dir: str) -> Dict[str, Any]:
    """How far the live site is behind this computer's latest release. Uploads nothing."""
    status: Dict[str, Any] = {"running": publish_running(base_dir), "last": last_publish_outcome(base_dir)}
    try:
        upload_site = _upload_site_module(base_dir)
        local = json.loads(Path(base_dir, "database", "release.json").read_text(encoding="utf-8"))["files"]
        live = upload_site.read_live_release(_site_url(base_dir))
        uploads, deletions = upload_site.plan(local, live)
        status.update(changes=len(uploads), deletions=len(deletions),
                      up_to_date=not uploads and not deletions and live == local)
    except SystemExit as stop:
        status["error"] = str(stop)
    except Exception as error:  # network, missing release: show it rather than fail the page
        status["error"] = f"Couldn't compare with the live site ({error})."
    return status


def start_publish(base_dir: str) -> bool:
    """Start the one-command upload in the background; False if one is already running."""
    if publish_running(base_dir):
        return False
    log = open(Path(base_dir, PUBLISH_LOG), "w", encoding="utf-8")
    log.write(f"Publishing started {datetime.now().strftime('%d %b %Y, %H:%M')}\n")
    log.flush()
    process = subprocess.Popen(
        [sys.executable, os.path.join(base_dir, "scripts", "upload_site.py")],
        cwd=base_dir, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        start_new_session=True,  # no terminal: a missing password fails clearly instead of waiting
    )
    log.close()
    Path(base_dir, PUBLISH_PID).write_text(str(process.pid), encoding="utf-8")
    _PUBLISH_PROCESSES[base_dir] = process
    return True


def load_price_benchmark(conn: sqlite3.Connection, out_dir: str) -> List[int]:
    """Read the fixed sample beside its SQLite database; never select replacements."""
    databases = conn.execute("PRAGMA database_list").fetchall()
    database_path = next((row["file"] for row in databases if row["name"] == "main"), "")
    path = os.path.join(os.path.dirname(database_path) if database_path else out_dir, "price_benchmark.json")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as handle:
        settings = json.load(handle)
    values = settings.get("shop_ids", [])
    if settings.get("version") != 1 or not isinstance(values, list) or not 1 <= len(values) <= 20:
        raise ValueError("Price benchmark needs between 1 and 20 fixed shop IDs")
    if any(type(value) is not int or value <= 0 for value in values) or len(set(values)) != len(values):
        raise ValueError("Price benchmark IDs must be unique positive integers")
    return values


# -----------------------------------------------------------------------------
# DB helpers
# -----------------------------------------------------------------------------

def db_connect(db_path: str) -> sqlite3.Connection:
    """Connect to SQLite with foreign keys enabled and Row dict-like access."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def db_init(conn: sqlite3.Connection) -> None:
    """Create schema if missing.

    Since you're rebuilding the database from scratch, we create the full schema
    here (compatible with scraper + this app).
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS shops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            city TEXT NOT NULL,
            shop_url TEXT NOT NULL,
            show_in_admin INTEGER NOT NULL DEFAULT 1,
            is_closed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(name, city)
        );

        CREATE TABLE IF NOT EXISTS menus (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL UNIQUE,
            fetched_at_utc TEXT NOT NULL,
            source_page_url TEXT NOT NULL,
            image_url TEXT NOT NULL,
            local_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            status TEXT NOT NULL,   -- 'new' | 'processed' | 'error'
            error TEXT DEFAULT '',
            FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS menu_images (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            menu_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            image_url TEXT NOT NULL,
            local_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            UNIQUE(menu_id, position),
            FOREIGN KEY(menu_id) REFERENCES menus(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS growers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS price_confirmations (
            shop_id INTEGER NOT NULL,
            strain_id INTEGER NOT NULL,
            package_weight_g REAL NOT NULL,
            is_legal INTEGER NOT NULL DEFAULT 0,
            price_amount REAL NOT NULL,
            confirmed_at_utc TEXT NOT NULL,
            PRIMARY KEY(shop_id, strain_id, package_weight_g, is_legal)
        );

        CREATE TABLE IF NOT EXISTS site_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'News',
            link_url TEXT NOT NULL DEFAULT '',
            link_label TEXT NOT NULL DEFAULT '',
            published_at_utc TEXT NOT NULL,
            is_published INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS strains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name_normalised TEXT NOT NULL UNIQUE,
            name_display TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS menu_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL,
            strain_id INTEGER NOT NULL,
            base_type TEXT NOT NULL,
            is_cali INTEGER NOT NULL DEFAULT 0,
            is_legal INTEGER NOT NULL DEFAULT 0,
            grower TEXT NOT NULL DEFAULT '',
            price_currency TEXT NOT NULL,
            price_amount REAL NOT NULL,
            price_unit TEXT NOT NULL,
            package_price_amount REAL NOT NULL DEFAULT 0,
            package_weight_g REAL NOT NULL DEFAULT 1,
            notes TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(shop_id, strain_id, package_weight_g, is_legal),
            FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE,
            FOREIGN KEY(strain_id) REFERENCES strains(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shop_offerings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL,
            strain_id INTEGER NOT NULL,
            base_type TEXT NOT NULL,
            is_cali INTEGER NOT NULL DEFAULT 0,
            is_legal INTEGER NOT NULL DEFAULT 0,
            grower TEXT NOT NULL DEFAULT '',
            price_currency TEXT NOT NULL,
            price_amount REAL NOT NULL,
            price_unit TEXT NOT NULL,
            package_price_amount REAL NOT NULL DEFAULT 0,
            package_weight_g REAL NOT NULL DEFAULT 1,
            notes TEXT DEFAULT '',
            status TEXT NOT NULL,                   -- 'active' | 'discontinued'
            discontinued_reason TEXT DEFAULT '',
            discontinued_since_utc TEXT DEFAULT '',
            discontinued_until_utc TEXT DEFAULT '',
            last_seen_at_utc TEXT NOT NULL,
            manual_status_lock INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(shop_id, strain_id, package_weight_g, is_legal),
            FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE,
            FOREIGN KEY(strain_id) REFERENCES strains(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS menu_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL,
            fetched_at_utc TEXT NOT NULL,
            source_page_url TEXT NOT NULL,
            image_url TEXT NOT NULL,
            local_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS offering_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_id INTEGER NOT NULL,
            strain_id INTEGER NOT NULL,
            menu_history_id INTEGER,
            observed_at_utc TEXT NOT NULL,
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            base_type TEXT NOT NULL,
            is_cali INTEGER NOT NULL DEFAULT 0,
            is_legal INTEGER NOT NULL DEFAULT 0,
            grower TEXT NOT NULL DEFAULT '',
            price_currency TEXT NOT NULL,
            price_amount REAL NOT NULL,
            price_unit TEXT NOT NULL,
            package_price_amount REAL NOT NULL DEFAULT 0,
            package_weight_g REAL NOT NULL DEFAULT 1,
            notes TEXT DEFAULT '',
            source TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE,
            FOREIGN KEY(strain_id) REFERENCES strains(id) ON DELETE CASCADE,
            FOREIGN KEY(menu_history_id) REFERENCES menu_history(id) ON DELETE SET NULL
        );

        CREATE INDEX IF NOT EXISTS idx_menus_status ON menus(status);
        CREATE INDEX IF NOT EXISTS idx_menu_images_menu ON menu_images(menu_id, position);
        CREATE INDEX IF NOT EXISTS idx_menu_entries_shop ON menu_entries(shop_id);
        CREATE INDEX IF NOT EXISTS idx_offerings_shop ON shop_offerings(shop_id);
        CREATE INDEX IF NOT EXISTS idx_offerings_status ON shop_offerings(status);
        CREATE INDEX IF NOT EXISTS idx_menu_history_shop ON menu_history(shop_id, fetched_at_utc);
        CREATE INDEX IF NOT EXISTS idx_menu_history_sha ON menu_history(sha256);
        CREATE INDEX IF NOT EXISTS idx_offering_history_shop ON offering_history(shop_id, observed_at_utc);
        CREATE INDEX IF NOT EXISTS idx_offering_history_strain ON offering_history(strain_id, observed_at_utc);
        CREATE INDEX IF NOT EXISTS idx_site_updates_published ON site_updates(is_published, published_at_utc);
        """
    )
    # Backward-compatible migration for existing DBs.
    shop_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(shops);").fetchall()}
    if "show_in_admin" not in shop_cols:
        conn.execute("ALTER TABLE shops ADD COLUMN show_in_admin INTEGER NOT NULL DEFAULT 1;")
    if "is_closed" not in shop_cols:
        conn.execute("ALTER TABLE shops ADD COLUMN is_closed INTEGER NOT NULL DEFAULT 0;")
    # Details read from each coffeeshopmenus page by scrape_update_menus.py.
    for table, column_name in (("shops", "address"), ("shops", "info_url"), ("menus", "source_menu_date")):
        existing = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table});").fetchall()}
        if column_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_name} TEXT NOT NULL DEFAULT '';")

    migration_columns = {
        "menu_entries": [
            ("grower", "TEXT NOT NULL DEFAULT ''"),
            ("package_price_amount", "REAL NOT NULL DEFAULT 0"),
            ("package_weight_g", "REAL NOT NULL DEFAULT 1"),
            ("is_legal", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "shop_offerings": [
            ("grower", "TEXT NOT NULL DEFAULT ''"),
            ("package_price_amount", "REAL NOT NULL DEFAULT 0"),
            ("package_weight_g", "REAL NOT NULL DEFAULT 1"),
            ("is_legal", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "offering_history": [
            ("grower", "TEXT NOT NULL DEFAULT ''"),
            ("package_price_amount", "REAL NOT NULL DEFAULT 0"),
            ("package_weight_g", "REAL NOT NULL DEFAULT 1"),
            ("is_legal", "INTEGER NOT NULL DEFAULT 0"),
        ],
    }
    for table, columns in migration_columns.items():
        existing = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table});").fetchall()}
        for column_name, column_sql in columns:
            if column_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_name} {column_sql};")
        conn.execute(
            f"""
            UPDATE {table}
            SET package_price_amount = price_amount
            WHERE package_price_amount <= 0;
            """
        )

    # Older databases allowed only one row per shop/strain. Rebuild the two
    # current-state tables once so each package weight can coexist, while a
    # regulated-project version remains a distinct option at the same weight.
    variant_migration = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'package_variants_v1';"
    ).fetchone()
    if not variant_migration:
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.executescript(
            """
            ALTER TABLE menu_entries RENAME TO menu_entries_legacy_variants;
            CREATE TABLE menu_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL,
                strain_id INTEGER NOT NULL,
                base_type TEXT NOT NULL,
                is_cali INTEGER NOT NULL DEFAULT 0,
                is_legal INTEGER NOT NULL DEFAULT 0,
                grower TEXT NOT NULL DEFAULT '',
                price_currency TEXT NOT NULL,
                price_amount REAL NOT NULL,
                price_unit TEXT NOT NULL,
                package_price_amount REAL NOT NULL DEFAULT 0,
                package_weight_g REAL NOT NULL DEFAULT 1,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(shop_id, strain_id, package_weight_g, is_legal),
                FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE,
                FOREIGN KEY(strain_id) REFERENCES strains(id) ON DELETE CASCADE
            );
            INSERT INTO menu_entries(
                id, shop_id, strain_id, base_type, is_cali, is_legal, grower,
                price_currency, price_amount, price_unit, package_price_amount,
                package_weight_g, notes, created_at
            )
            SELECT id, shop_id, strain_id, base_type, is_cali,
                   CASE WHEN LOWER(COALESCE(notes, '')) LIKE '%legal flower%' THEN 1 ELSE COALESCE(is_legal, 0) END,
                   grower, price_currency, price_amount, price_unit,
                   package_price_amount, package_weight_g, notes, created_at
            FROM menu_entries_legacy_variants;
            DROP TABLE menu_entries_legacy_variants;
            CREATE INDEX idx_menu_entries_shop ON menu_entries(shop_id);

            ALTER TABLE shop_offerings RENAME TO shop_offerings_legacy_variants;
            CREATE TABLE shop_offerings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shop_id INTEGER NOT NULL,
                strain_id INTEGER NOT NULL,
                base_type TEXT NOT NULL,
                is_cali INTEGER NOT NULL DEFAULT 0,
                is_legal INTEGER NOT NULL DEFAULT 0,
                grower TEXT NOT NULL DEFAULT '',
                price_currency TEXT NOT NULL,
                price_amount REAL NOT NULL,
                price_unit TEXT NOT NULL,
                package_price_amount REAL NOT NULL DEFAULT 0,
                package_weight_g REAL NOT NULL DEFAULT 1,
                notes TEXT DEFAULT '',
                status TEXT NOT NULL,
                discontinued_reason TEXT DEFAULT '',
                discontinued_since_utc TEXT DEFAULT '',
                discontinued_until_utc TEXT DEFAULT '',
                last_seen_at_utc TEXT NOT NULL,
                manual_status_lock INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(shop_id, strain_id, package_weight_g, is_legal),
                FOREIGN KEY(shop_id) REFERENCES shops(id) ON DELETE CASCADE,
                FOREIGN KEY(strain_id) REFERENCES strains(id) ON DELETE CASCADE
            );
            INSERT INTO shop_offerings(
                id, shop_id, strain_id, base_type, is_cali, is_legal, grower,
                price_currency, price_amount, price_unit, package_price_amount,
                package_weight_g, notes, status, discontinued_reason,
                discontinued_since_utc, discontinued_until_utc, last_seen_at_utc,
                manual_status_lock, created_at, updated_at
            )
            SELECT id, shop_id, strain_id, base_type, is_cali,
                   CASE WHEN LOWER(COALESCE(notes, '')) LIKE '%legal flower%' THEN 1 ELSE COALESCE(is_legal, 0) END,
                   grower, price_currency, price_amount, price_unit,
                   package_price_amount, package_weight_g, notes, status,
                   discontinued_reason, discontinued_since_utc,
                   discontinued_until_utc, last_seen_at_utc, manual_status_lock,
                   created_at, updated_at
            FROM shop_offerings_legacy_variants;
            DROP TABLE shop_offerings_legacy_variants;
            CREATE INDEX idx_offerings_shop ON shop_offerings(shop_id);
            CREATE INDEX idx_offerings_status ON shop_offerings(status);
            """
        )
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES('package_variants_v1', '1');"
        )

    growers_seeded = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'growers_catalogue_seeded';"
    ).fetchone()
    if not growers_seeded:
        existing_growers = {
            str(r["grower"]).strip()
            for r in conn.execute(
                """
                SELECT grower FROM menu_entries
                UNION
                SELECT grower FROM shop_offerings
                UNION
                SELECT grower FROM offering_history;
                """
            ).fetchall()
            if str(r["grower"] or "").strip()
        }
        existing_growers.update(KNOWN_GROWERS)
        now = utc_now_iso()
        for grower in sorted(existing_growers, key=str.lower):
            conn.execute(
                "INSERT OR IGNORE INTO growers(name, created_at) VALUES(?, ?);",
                (grower, now),
            )
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES('growers_catalogue_seeded', '1');"
        )
    conn.commit()


# -----------------------------------------------------------------------------
# Normalisation and parsing
# -----------------------------------------------------------------------------

def normalise_strain_name(name: str) -> Tuple[str, str]:
    """Return (normalised, display) names.

    - Normalised: stable for uniqueness / matching.
    - Display: preserves well-known letter+digit codes (e.g. AK47, G13).
    """
    raw = (name or "").strip()
    if not raw:
        return "", ""

    # Collapse internal whitespace but otherwise preserve the user's intended capitalisation.
    # This is important for names like "Kosher OG" which should not be coerced to "Kosher Og".
    s = re.sub(r"\s+", " ", raw).strip()

    # Codes like AK47 / G13 (contains digits, short, safe chars)
    # For these, we prefer an uppercase normalised key and a display that keeps letters uppercase.
    if re.search(r"\d", s) and re.fullmatch(r"[A-Za-z0-9\- ]+", s) and len(s) <= 24:
        display = " ".join("".join(ch.upper() if ch.isalpha() else ch for ch in tok) for tok in s.split(" "))
        return display.upper(), display

    # Default behaviour:
    # - display: preserve the user's formatting (after whitespace collapse)
    # - normalised: lower-case key for stable uniqueness/matching
    display = s
    normalised = s.lower()
    return normalised, display


def parse_price_amount(text: str) -> float:
    """Parse a numeric price amount.

    Accepts: 12 / 12.5 / 12,5
    """
    t = (text or "").strip()
    if not t:
        raise ValueError("Price amount is required.")
    t = t.replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", t):
        raise ValueError("Price amount must be a number (e.g. 12 or 12.5).")
    return float(t)


def parse_positive_decimal(text: str, field_name: str) -> float:
    """Parse a positive decimal field."""
    value = parse_price_amount(text)
    if value <= 0:
        raise ValueError(f"{field_name} must be greater than zero.")
    return value


def resolve_package_weight(package_weight_choice: str, package_weight_custom: str) -> float:
    """Return the selected package weight in grams."""
    choice = (package_weight_choice or "").strip()
    if choice == "custom":
        choice = (package_weight_custom or "").strip()
    if not choice:
        return 1.0
    choice = re.sub(r"\s*g\s*$", "", choice, flags=re.IGNORECASE)
    return parse_positive_decimal(choice, "Package weight")


def normalised_price_per_gram(package_price_amount: float, package_weight_g: float) -> float:
    """Return a comparable per-gram price from the entered pack price."""
    if package_weight_g <= 0:
        raise ValueError("Package weight must be greater than zero.")
    return package_price_amount / package_weight_g


def resolve_grower(grower_choice: str, grower_custom: str) -> str:
    """Return a clean grower label from the select/custom pair."""
    choice = (grower_choice or "").strip()
    custom = re.sub(r"\s+", " ", (grower_custom or "").strip())
    if choice == "custom":
        return custom
    return choice


# -----------------------------------------------------------------------------
# CRUD helpers
# -----------------------------------------------------------------------------

def upsert_strain(conn: sqlite3.Connection, name: str) -> int:
    """Insert a strain if missing; return strain_id.

    Used for adding menu entries. Editing resolves a strain without changing an
    existing shared name; explicit global corrections use `rename_or_merge_strain_id`.
    """
    norm, disp = normalise_strain_name(name)
    if not norm:
        raise ValueError("Strain name cannot be blank.")

    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO strains(name_normalised, name_display, created_at)
        VALUES(?, ?, ?)
        ON CONFLICT(name_normalised) DO UPDATE SET
            name_display = excluded.name_display;
        """,
        (norm, disp, now),
    )
    row = conn.execute("SELECT id FROM strains WHERE name_normalised = ?;", (norm,)).fetchone()
    assert row is not None
    conn.commit()
    return int(row["id"])


def rename_or_merge_strain_id(
    conn: sqlite3.Connection,
    current_strain_id: int,
    new_name: str,
) -> Tuple[bool, int, str]:
    """Rename a strain in-place, or merge it into an existing strain.

    Why:
    - If OCR produced a wrong strain name, you don't want to create a second strain.
      You want to *correct* the existing strain.
    - The strains table uses UNIQUE(name_normalised). If the corrected name already exists,
      we should MERGE: repoint references and delete the old strain row.

    Returns:
      (ok, resulting_strain_id, message)
    """
    new_norm, new_disp = normalise_strain_name(new_name)
    if not new_norm:
        return False, current_strain_id, "Strain name cannot be blank."

    # Fetch current
    cur_row = conn.execute(
        "SELECT id, name_normalised, name_display FROM strains WHERE id = ?;",
        (current_strain_id,),
    ).fetchone()
    if not cur_row:
        return False, current_strain_id, "Strain not found."

    current_norm = str(cur_row["name_normalised"])
    current_disp = str(cur_row["name_display"])

    # If nothing materially changes, still allow display update (e.g. user fixes casing)
    if new_norm == current_norm and new_disp == current_disp:
        return True, current_strain_id, (
            f"No changes to strain name (submitted='{new_disp}', stored='{current_disp}')."
        )

    # Does another strain already use the target normalised name?
    existing = conn.execute(
        "SELECT id FROM strains WHERE name_normalised = ?;",
        (new_norm,),
    ).fetchone()

    # Wrap rename/merge in a transaction so we don't leave partial state
    try:
        conn.execute("BEGIN;")

        if existing and int(existing["id"]) != current_strain_id:
            # MERGE: move all references from current_strain_id -> existing_id
            target_id = int(existing["id"])

            # Resolve UNIQUE(shop_id, strain_id) collisions in menu_entries
            conn.execute(
                """
                DELETE FROM menu_entries
                WHERE strain_id = ?
                  AND EXISTS (
                      SELECT 1
                      FROM menu_entries me2
                      WHERE me2.shop_id = menu_entries.shop_id
                        AND me2.strain_id = ?
                        AND me2.package_weight_g = menu_entries.package_weight_g
                        AND me2.is_legal = menu_entries.is_legal
                  );
                """,
                (current_strain_id, target_id),
            )
            conn.execute(
                "UPDATE menu_entries SET strain_id = ? WHERE strain_id = ?;",
                (target_id, current_strain_id),
            )

            # Resolve UNIQUE(shop_id, strain_id) collisions in shop_offerings
            conn.execute(
                """
                DELETE FROM shop_offerings
                WHERE strain_id = ?
                  AND EXISTS (
                      SELECT 1
                      FROM shop_offerings so2
                      WHERE so2.shop_id = shop_offerings.shop_id
                        AND so2.strain_id = ?
                        AND so2.package_weight_g = shop_offerings.package_weight_g
                        AND so2.is_legal = shop_offerings.is_legal
                  );
                """,
                (current_strain_id, target_id),
            )
            conn.execute(
                "UPDATE shop_offerings SET strain_id = ? WHERE strain_id = ?;",
                (target_id, current_strain_id),
            )
            conn.execute(
                "UPDATE offering_history SET strain_id = ? WHERE strain_id = ?;",
                (target_id, current_strain_id),
            )

            # Delete the old strain row
            conn.execute("DELETE FROM strains WHERE id = ?;", (current_strain_id,))

            # Also update the target display name to the canonical "corrected" display
            # (useful if the target exists but has a slightly different display string)
            conn.execute(
                "UPDATE strains SET name_display = ? WHERE id = ?;",
                (new_disp, target_id),
            )

            conn.execute("COMMIT;")
            return True, target_id, f"Merged into existing strain: {new_disp}"

        # RENAME in-place (no conflict)
        conn.execute(
            """
            UPDATE strains
            SET name_normalised = ?,
                name_display = ?
            WHERE id = ?;
            """,
            (new_norm, new_disp, current_strain_id),
        )
        conn.execute("COMMIT;")
        return True, current_strain_id, f"Renamed strain to: {new_disp}"

    except Exception as e:
        conn.execute("ROLLBACK;")
        return False, current_strain_id, f"Rename/merge failed: {e}"


def sync_offering_from_menu_entry(
    conn: sqlite3.Connection,
    shop_id: int,
    strain_id: int,
    base_type: str,
    is_cali: bool,
    is_legal: bool,
    grower: str,
    price_currency: str,
    price_amount: float,
    package_price_amount: float,
    package_weight_g: float,
    notes: str,
) -> None:
    """Upsert into shop_offerings using the latest values from a menu entry."""
    now = utc_now_iso()
    is_cali_int = 1 if bool(is_cali) else 0

    conn.execute(
        """
        INSERT INTO shop_offerings(
            shop_id, strain_id,
            base_type, is_cali, is_legal,
            grower,
            price_currency, price_amount, price_unit,
            package_price_amount, package_weight_g,
            notes,
            status,
            discontinued_reason, discontinued_since_utc, discontinued_until_utc,
            last_seen_at_utc,
            manual_status_lock,
            created_at, updated_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', '', '', '', ?, 0, ?, ?)
        ON CONFLICT(shop_id, strain_id, package_weight_g, is_legal) DO UPDATE SET
            base_type = excluded.base_type,
            is_cali = excluded.is_cali,
            is_legal = excluded.is_legal,
            grower = excluded.grower,
            price_currency = excluded.price_currency,
            price_amount = excluded.price_amount,
            price_unit = excluded.price_unit,
            package_price_amount = excluded.package_price_amount,
            package_weight_g = excluded.package_weight_g,
            notes = excluded.notes,
            last_seen_at_utc = excluded.last_seen_at_utc,
            updated_at = excluded.updated_at,
            status = CASE
                WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.status
                ELSE 'active'
            END,
            discontinued_reason = CASE
                WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.discontinued_reason
                ELSE ''
            END,
            discontinued_since_utc = CASE
                WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.discontinued_since_utc
                ELSE ''
            END,
            discontinued_until_utc = CASE
                WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.discontinued_until_utc
                ELSE ''
            END;
        """,
        (
            shop_id,
            strain_id,
            base_type,
            is_cali_int,
            1 if bool(is_legal) else 0,
            (grower or "").strip(),
            price_currency,
            float(price_amount),
            DEFAULT_UNIT,
            float(package_price_amount),
            float(package_weight_g),
            (notes or "").strip(),
            now,
            now,
            now,
        ),
    )


def latest_menu_history_id_for_shop(conn: sqlite3.Connection, shop_id: int) -> Optional[int]:
    """Return the history row for the current menu image when available."""
    current = conn.execute(
        "SELECT sha256 FROM menus WHERE shop_id = ?;",
        (shop_id,),
    ).fetchone()
    current_sha = str(current["sha256"] or "") if current else ""
    if current_sha:
        row = conn.execute(
            """
            SELECT id
            FROM menu_history
            WHERE shop_id = ? AND sha256 = ?
            ORDER BY fetched_at_utc DESC, id DESC
            LIMIT 1;
            """,
            (shop_id, current_sha),
        ).fetchone()
        if row:
            return int(row["id"])

    row = conn.execute(
        """
        SELECT id
        FROM menu_history
        WHERE shop_id = ?
        ORDER BY fetched_at_utc DESC, id DESC
        LIMIT 1;
        """,
        (shop_id,),
    ).fetchone()
    return int(row["id"]) if row else None


def record_offering_history(
    conn: sqlite3.Connection,
    shop_id: int,
    strain_id: int,
    menu_history_id: Optional[int],
    event_type: str,
    status: str,
    base_type: str,
    is_cali: Any,
    is_legal: Any,
    grower: str,
    price_currency: str,
    price_amount: Any,
    price_unit: str,
    package_price_amount: Any,
    package_weight_g: Any,
    notes: str,
    source: str,
    observed_at_utc: Optional[str] = None,
) -> None:
    """Append one offering observation for future trend/history views."""
    now = observed_at_utc or utc_now_iso()
    conn.execute(
        """
        INSERT INTO offering_history(
            shop_id, strain_id, menu_history_id,
            observed_at_utc, event_type, status,
            base_type, is_cali, is_legal, grower, price_currency, price_amount, price_unit,
            package_price_amount, package_weight_g,
            notes, source, created_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            int(shop_id),
            int(strain_id),
            menu_history_id,
            now,
            event_type,
            status,
            (base_type or "").strip().lower(),
            1 if bool(is_cali) else 0,
            1 if bool(is_legal) else 0,
            (grower or "").strip(),
            (price_currency or DEFAULT_CURRENCY).strip() or DEFAULT_CURRENCY,
            float(price_amount),
            (price_unit or DEFAULT_UNIT).strip() or DEFAULT_UNIT,
            float(package_price_amount),
            float(package_weight_g),
            (notes or "").strip(),
            source,
            now,
        ),
    )


def preferred_base_type_for_strain_id(conn: sqlite3.Connection, strain_id: int) -> str:
    """Return the best-known base_type for a strain from existing entries/offerings."""
    row = conn.execute(
        """
        SELECT base_type
        FROM (
            SELECT base_type,
                   COUNT(*) AS use_count,
                   MAX(last_seen) AS latest_seen,
                   MAX(source_rank) AS source_rank
            FROM (
                SELECT so.base_type AS base_type,
                       so.updated_at AS last_seen,
                       2 AS source_rank
                FROM shop_offerings so
                WHERE so.strain_id = ?

                UNION ALL

                SELECT me.base_type AS base_type,
                       me.created_at AS last_seen,
                       1 AS source_rank
                FROM menu_entries me
                WHERE me.strain_id = ?
            ) typed_rows
            GROUP BY base_type
        )
        ORDER BY use_count DESC, source_rank DESC, latest_seen DESC, base_type
        LIMIT 1;
        """,
        (strain_id, strain_id),
    ).fetchone()
    return str(row["base_type"] or "") if row else ""


def strain_suggestion_items(conn: sqlite3.Connection, query: str, limit: int = 12) -> List[Dict[str, Any]]:
    """Rank dictionary matches without changing any strain or menu records."""
    def words(value: str) -> List[str]:
        return re.findall(r"[^\W_]+", value.casefold())

    query = (query or '').strip()
    if len(query) > 160:
        return []
    tokens = words(query)
    if query and not tokens:
        return []
    phrase = " ".join(tokens)
    compact = "".join(tokens)
    candidates = conn.execute(
        """
        SELECT st.id, st.name_display, COALESCE(used.shop_count, 0) AS shop_count
        FROM strains st
        LEFT JOIN (
            SELECT strain_id, COUNT(*) AS shop_count
            FROM (
                SELECT strain_id, shop_id FROM shop_offerings WHERE status = 'active'
                UNION
                SELECT strain_id, shop_id FROM menu_entries
            ) appearances
            GROUP BY strain_id
        ) used ON used.strain_id = st.id;
        """
    ).fetchall()
    ranked = []
    for row in candidates:
        name_tokens = words(row['name_display'])
        name = " ".join(name_tokens)
        name_compact = "".join(name_tokens)
        if not tokens:
            match = 0
        elif phrase == name or compact == name_compact:
            match = 0
        elif name.startswith(phrase) or name_compact.startswith(compact):
            match = 1
        elif all(any(word.startswith(token) for word in name_tokens) for token in tokens):
            match = 2
        elif phrase in name:
            match = 3
        elif all(token in name for token in tokens):
            match = 4
        else:
            continue
        score = (match, -int(row['shop_count']), len(name_tokens), len(name), name)
        ranked.append((score, row))
    ranked.sort(key=lambda item: item[0])
    return [
        {'name_display': row['name_display'], 'base_type': preferred_base_type_for_strain_id(conn, int(row['id']))}
        for _score, row in ranked[:max(1, min(limit, 30))]
    ]


def consolidate_base_type_for_strain(
    conn: sqlite3.Connection,
    strain_id: int,
    base_type: str,
) -> Tuple[int, int]:
    """Apply one base_type to all current entries and offerings for a strain."""
    now = utc_now_iso()
    menu_rows = conn.execute(
        """
        UPDATE menu_entries
        SET base_type = ?
        WHERE strain_id = ?
          AND base_type <> ?;
        """,
        (base_type, strain_id, base_type),
    ).rowcount

    offering_rows = conn.execute(
        """
        UPDATE shop_offerings
        SET base_type = ?,
            updated_at = ?
        WHERE strain_id = ?
          AND base_type <> ?;
        """,
        (base_type, now, strain_id, base_type),
    ).rowcount
    return int(menu_rows or 0), int(offering_rows or 0)


def add_or_update_menu_entry(
    conn: sqlite3.Connection,
    shop_id: int,
    strain_name: str,
    base_type: str,
    is_cali: bool,
    is_legal: bool,
    grower_choice: str,
    grower_custom: str,
    price_currency: str,
    package_price_amount_text: str,
    package_weight_choice: str,
    package_weight_custom: str,
    notes: str,
    consolidate_type: bool = False,
) -> Tuple[bool, str]:
    """Upsert a row in menu_entries for this shop/strain (add flow)."""
    base_type = (base_type or "").strip().lower()
    if base_type not in VALID_BASE_TYPES:
        return False, f"Base type must be one of: {', '.join(VALID_BASE_TYPES)}"

    price_currency = (price_currency or DEFAULT_CURRENCY).strip()
    if price_currency not in SUPPORTED_CURRENCIES:
        return False, f"Currency must be one of: {', '.join(SUPPORTED_CURRENCIES)}"

    try:
        package_price_amount = parse_positive_decimal(package_price_amount_text, "Price amount")
        package_weight_g = resolve_package_weight(package_weight_choice, package_weight_custom)
        price_amount = normalised_price_per_gram(package_price_amount, package_weight_g)
    except ValueError as e:
        return False, str(e)

    grower = resolve_grower(grower_choice, grower_custom)

    try:
        strain_id = upsert_strain(conn, strain_name)
    except ValueError as e:
        return False, str(e)

    now = utc_now_iso()
    is_cali_int = 1 if bool(is_cali) else 0

    conn.execute(
        """
        INSERT INTO menu_entries(
            shop_id, strain_id, base_type, is_cali, is_legal,
            grower,
            price_currency, price_amount, price_unit,
            package_price_amount, package_weight_g,
            notes, created_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(shop_id, strain_id, package_weight_g, is_legal) DO UPDATE SET
            base_type = excluded.base_type,
            is_cali = excluded.is_cali,
            is_legal = excluded.is_legal,
            grower = excluded.grower,
            price_currency = excluded.price_currency,
            price_amount = excluded.price_amount,
            price_unit = excluded.price_unit,
            package_price_amount = excluded.package_price_amount,
            package_weight_g = excluded.package_weight_g,
            notes = excluded.notes,
            created_at = excluded.created_at;
        """,
        (
            shop_id,
            strain_id,
            base_type,
            is_cali_int,
            1 if bool(is_legal) else 0,
            grower,
            price_currency,
            price_amount,
            DEFAULT_UNIT,
            package_price_amount,
            package_weight_g,
            (notes or "").strip(),
            now,
        ),
    )

    # Keep catalogue in sync so entries are visible immediately.
    sync_offering_from_menu_entry(
        conn,
        shop_id=shop_id,
        strain_id=strain_id,
        base_type=base_type,
        is_cali=bool(is_cali_int),
        is_legal=bool(is_legal),
        grower=grower,
        price_currency=price_currency,
        price_amount=price_amount,
        package_price_amount=package_price_amount,
        package_weight_g=package_weight_g,
        notes=(notes or "").strip(),
    )

    msg = "Saved."
    if consolidate_type:
        menu_rows, offering_rows = consolidate_base_type_for_strain(conn, strain_id, base_type)
        touched = menu_rows + offering_rows
        if touched > 0:
            msg = f"Saved. Consolidated type '{base_type}' across {touched} existing rows."
        else:
            msg = f"Saved. Type '{base_type}' was already consistent."

    conn.commit()
    return True, msg


def update_menu_entry_by_id(
    conn: sqlite3.Connection,
    shop_id: int,
    entry_id: int,
    new_strain_name: str,
    base_type: str,
    is_cali: bool,
    is_legal: bool,
    grower_choice: str,
    grower_custom: str,
    price_currency: str,
    package_price_amount_text: str,
    package_weight_choice: str,
    package_weight_custom: str,
    notes: str,
) -> Tuple[bool, str]:
    """Edit one shop's entry atomically, without renaming shared strain records."""
    base_type = (base_type or "").strip().lower()
    if base_type not in VALID_BASE_TYPES:
        return False, f"Base type must be one of: {', '.join(VALID_BASE_TYPES)}"
    price_currency = (price_currency or DEFAULT_CURRENCY).strip()
    if price_currency not in SUPPORTED_CURRENCIES:
        return False, f"Currency must be one of: {', '.join(SUPPORTED_CURRENCIES)}"
    try:
        package_price_amount = parse_positive_decimal(package_price_amount_text, "Price amount")
        package_weight_g = resolve_package_weight(package_weight_choice, package_weight_custom)
        price_amount = normalised_price_per_gram(package_price_amount, package_weight_g)
    except ValueError as exc:
        return False, str(exc)
    new_norm, new_disp = normalise_strain_name(new_strain_name)
    if not new_norm:
        return False, "Strain name cannot be blank."
    grower = resolve_grower(grower_choice, grower_custom)
    now = utc_now_iso()
    is_cali_int = 1 if is_cali else 0
    is_legal_int = 1 if is_legal else 0

    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT * FROM menu_entries WHERE id = ? AND shop_id = ?;",
                (entry_id, shop_id),
            ).fetchone()
            if not existing:
                return False, "Entry not found."

            # Resolve the desired identity without modifying an existing dictionary name.
            # Global corrections belong exclusively to the explicit consolidation tool.
            target = conn.execute(
                "SELECT id, name_display FROM strains WHERE name_normalised = ?;", (new_norm,)
            ).fetchone()
            if not target:
                conn.execute(
                    "INSERT INTO strains(name_normalised, name_display, created_at) VALUES(?, ?, ?);",
                    (new_norm, new_disp, now),
                )
                target = conn.execute(
                    "SELECT id, name_display FROM strains WHERE name_normalised = ?;", (new_norm,)
                ).fetchone()
            resulting_strain_id = int(target["id"])
            clash = conn.execute(
                """SELECT id FROM menu_entries
                   WHERE shop_id = ? AND strain_id = ? AND package_weight_g = ?
                     AND is_legal = ? AND id != ?;""",
                (shop_id, resulting_strain_id, package_weight_g, is_legal_int, entry_id),
            ).fetchone()
            if clash:
                raise ValueError(
                    f"This shop already has {target['name_display']} at {package_weight_g:g}g"
                    f"{' in the legal project' if is_legal else ''}. Edit that entry instead; both entries are unchanged."
                )

            old_key = (int(existing["strain_id"]), float(existing["package_weight_g"]), int(existing["is_legal"] or 0))
            new_key = (resulting_strain_id, package_weight_g, is_legal_int)
            conn.execute(
                """UPDATE menu_entries SET strain_id = ?, base_type = ?, is_cali = ?, is_legal = ?,
                       grower = ?, price_currency = ?, price_amount = ?, price_unit = ?,
                       package_price_amount = ?, package_weight_g = ?, notes = ?, created_at = ?
                   WHERE id = ? AND shop_id = ?;""",
                (resulting_strain_id, base_type, is_cali_int, is_legal_int, grower, price_currency,
                 price_amount, DEFAULT_UNIT, package_price_amount, package_weight_g,
                 (notes or "").strip(), now, entry_id, shop_id),
            )
            if old_key != new_key:
                # Retire only the replaced option at this shop; other shops, packs and
                # historical observations keep their original identity and values.
                conn.execute(
                    """UPDATE shop_offerings SET status = 'discontinued',
                           discontinued_reason = 'corrected menu entry', discontinued_since_utc = ?,
                           discontinued_until_utc = '', updated_at = ?
                       WHERE shop_id = ? AND strain_id = ? AND package_weight_g = ?
                         AND is_legal = ? AND status = 'active'
                         AND NOT EXISTS (
                             SELECT 1 FROM menu_entries me WHERE me.shop_id = shop_offerings.shop_id
                               AND me.strain_id = shop_offerings.strain_id
                               AND me.package_weight_g = shop_offerings.package_weight_g
                               AND me.is_legal = shop_offerings.is_legal
                         );""",
                    (now, now, shop_id, *old_key),
                )
            sync_offering_from_menu_entry(
                conn, shop_id=shop_id, strain_id=resulting_strain_id, base_type=base_type,
                is_cali=bool(is_cali_int), is_legal=bool(is_legal_int), grower=grower,
                price_currency=price_currency, price_amount=price_amount,
                package_price_amount=package_price_amount, package_weight_g=package_weight_g,
                notes=(notes or "").strip(),
            )
    except (sqlite3.Error, ValueError) as exc:
        return False, f"Save failed: {exc}"

    return True, (
        f"Updated this shop's entry: {target['name_display']} · {base_type}"
        f"{' (cali)' if is_cali_int else ''}, "
        f"{price_currency}{package_price_amount:.2f}/{package_weight_g:g}g"
    )


def delete_menu_entry_by_id(conn: sqlite3.Connection, shop_id: int, entry_id: int) -> None:
    """Delete a current menu entry by id (entry_id)."""
    conn.execute("DELETE FROM menu_entries WHERE id = ? AND shop_id = ?;", (entry_id, shop_id))
    conn.commit()


def normalise_entry_ids(entry_ids: Iterable[Any]) -> List[int]:
    """Convert submitted entry IDs to a sorted unique integer list."""
    clean_ids: List[int] = []
    for raw in entry_ids:
        try:
            entry_id = int(raw)
        except (TypeError, ValueError):
            continue
        if entry_id > 0:
            clean_ids.append(entry_id)
    return sorted(set(clean_ids))


def delete_menu_entries_by_ids(
    conn: sqlite3.Connection,
    shop_id: int,
    entry_ids: Iterable[Any],
) -> int:
    """Delete multiple current menu entries for one shop; returns rows removed."""
    clean_ids = normalise_entry_ids(entry_ids)
    if not clean_ids:
        return 0

    placeholders = ", ".join(["?"] * len(clean_ids))
    cur = conn.execute(
        f"DELETE FROM menu_entries WHERE shop_id = ? AND id IN ({placeholders});",
        (shop_id, *clean_ids),
    )
    conn.commit()
    return max(int(cur.rowcount or 0), 0)


def keep_only_menu_entries_by_ids(conn: sqlite3.Connection, shop_id: int, entry_ids: Iterable[Any]) -> Dict[str, int]:
    """Keep only selected current menu entries for one shop."""
    keep_ids = normalise_entry_ids(entry_ids)
    before = count_menu_entries_for_shop(conn, shop_id)
    if before <= 0:
        return {"before": 0, "after": 0, "removed": 0}

    if not keep_ids:
        conn.execute("DELETE FROM menu_entries WHERE shop_id = ?;", (shop_id,))
    else:
        placeholders = ", ".join(["?"] * len(keep_ids))
        conn.execute(
            f"DELETE FROM menu_entries WHERE shop_id = ? AND id NOT IN ({placeholders});",
            (shop_id, *keep_ids),
        )
    conn.commit()

    after = count_menu_entries_for_shop(conn, shop_id)
    return {"before": before, "after": after, "removed": max(before - after, 0)}


def count_menu_entries_for_shop(conn: sqlite3.Connection, shop_id: int) -> int:
    """Count current menu_entries rows for one shop."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM menu_entries WHERE shop_id = ?;",
        (shop_id,),
    ).fetchone()
    return int(row["n"] if row else 0)


def count_active_offerings_for_shop(conn: sqlite3.Connection, shop_id: int) -> int:
    """Count active shop_offerings rows for one shop."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM shop_offerings WHERE shop_id = ? AND status = 'active';",
        (shop_id,),
    ).fetchone()
    return int(row["n"] if row else 0)


def count_active_unlocked_offerings_for_shop(conn: sqlite3.Connection, shop_id: int) -> int:
    """Count active offerings that can be auto-discontinued (manual lock = 0)."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM shop_offerings
        WHERE shop_id = ?
          AND status = 'active'
          AND manual_status_lock = 0;
        """,
        (shop_id,),
    ).fetchone()
    return int(row["n"] if row else 0)


def count_would_auto_discontinue_for_shop(conn: sqlite3.Connection, shop_id: int) -> int:
    """Count active unlocked offerings that are absent from current menu_entries."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM shop_offerings
        WHERE shop_id = ?
          AND status = 'active'
          AND manual_status_lock = 0
          AND NOT EXISTS (
              SELECT 1 FROM menu_entries me
              WHERE me.shop_id = ?
                AND me.strain_id = shop_offerings.strain_id
                AND me.package_weight_g = shop_offerings.package_weight_g
                AND me.is_legal = shop_offerings.is_legal
          );
        """,
        (shop_id, shop_id),
    ).fetchone()
    return int(row["n"] if row else 0)


def load_menu_entries_from_active_offerings(
    conn: sqlite3.Connection,
    shop_id: int,
    replace: bool = True,
) -> int:
    """Populate current menu_entries from active offerings for a shop.

    This is a convenience helper for menu refreshes: clone active offerings into
    current entries, then remove/edit what changed on the newly published menu.
    """
    now = utc_now_iso()
    if replace:
        conn.execute("DELETE FROM menu_entries WHERE shop_id = ?;", (shop_id,))

    rows = conn.execute(
        """
        SELECT strain_id, base_type, is_cali, is_legal, grower,
               price_currency, price_amount, price_unit,
               package_price_amount, package_weight_g, notes
        FROM shop_offerings
        WHERE shop_id = ? AND status = 'active'
        ORDER BY id;
        """,
        (shop_id,),
    ).fetchall()

    for r in rows:
        conn.execute(
            """
            INSERT INTO menu_entries(
                shop_id, strain_id, base_type, is_cali, is_legal,
                grower,
                price_currency, price_amount, price_unit,
                package_price_amount, package_weight_g,
                notes, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shop_id, strain_id, package_weight_g, is_legal) DO UPDATE SET
                base_type = excluded.base_type,
                is_cali = excluded.is_cali,
                is_legal = excluded.is_legal,
                grower = excluded.grower,
                price_currency = excluded.price_currency,
                price_amount = excluded.price_amount,
                price_unit = excluded.price_unit,
                package_price_amount = excluded.package_price_amount,
                package_weight_g = excluded.package_weight_g,
                notes = excluded.notes,
                created_at = excluded.created_at;
            """,
            (
                shop_id,
                int(r["strain_id"]),
                r["base_type"],
                int(r["is_cali"]),
                int(r["is_legal"] or 0),
                r["grower"] or "",
                r["price_currency"],
                float(r["price_amount"]),
                r["price_unit"] or DEFAULT_UNIT,
                float(r["package_price_amount"] or r["price_amount"]),
                float(r["package_weight_g"] or 1),
                (r["notes"] or "").strip(),
                now,
            ),
        )

    conn.commit()
    return len(rows)


def reconcile_offerings_for_shop(conn: sqlite3.Connection, shop_id: int) -> None:
    """Reconcile shop_offerings with current menu_entries."""
    now = utc_now_iso()
    menu_history_id = latest_menu_history_id_for_shop(conn, shop_id)

    current = conn.execute(
        """
        SELECT me.strain_id, me.base_type, me.is_cali, me.is_legal, me.grower,
               me.price_currency, me.price_amount, me.price_unit,
               me.package_price_amount, me.package_weight_g, me.notes
        FROM menu_entries me
        WHERE me.shop_id = ?;
        """,
        (shop_id,),
    ).fetchall()

    for r in current:
        strain_id = int(r["strain_id"])
        record_offering_history(
            conn,
            shop_id=shop_id,
            strain_id=strain_id,
            menu_history_id=menu_history_id,
            event_type="seen_on_menu",
            status="active",
            base_type=r["base_type"],
            is_cali=r["is_cali"],
            is_legal=r["is_legal"],
            grower=r["grower"] or "",
            price_currency=r["price_currency"],
            price_amount=r["price_amount"],
            price_unit=r["price_unit"],
            package_price_amount=r["package_price_amount"],
            package_weight_g=r["package_weight_g"],
            notes=r["notes"] or "",
            source="finish_menu",
            observed_at_utc=now,
        )
        conn.execute(
            """
            INSERT INTO shop_offerings(
                shop_id, strain_id,
                base_type, is_cali, is_legal,
                grower,
                price_currency, price_amount, price_unit,
                package_price_amount, package_weight_g,
                notes,
                status,
                discontinued_reason, discontinued_since_utc, discontinued_until_utc,
                last_seen_at_utc,
                manual_status_lock,
                created_at, updated_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', '', '', '', ?, 0, ?, ?)
            ON CONFLICT(shop_id, strain_id, package_weight_g, is_legal) DO UPDATE SET
                base_type = excluded.base_type,
                is_cali = excluded.is_cali,
                is_legal = excluded.is_legal,
                grower = excluded.grower,
                price_currency = excluded.price_currency,
                price_amount = excluded.price_amount,
                price_unit = excluded.price_unit,
                package_price_amount = excluded.package_price_amount,
                package_weight_g = excluded.package_weight_g,
                notes = excluded.notes,
                last_seen_at_utc = excluded.last_seen_at_utc,
                updated_at = excluded.updated_at,
                status = CASE
                    WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.status
                    ELSE 'active'
                END,
                discontinued_reason = CASE
                    WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.discontinued_reason
                    ELSE ''
                END,
                discontinued_since_utc = CASE
                    WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.discontinued_since_utc
                    ELSE ''
                END,
                discontinued_until_utc = CASE
                    WHEN shop_offerings.manual_status_lock = 1 THEN shop_offerings.discontinued_until_utc
                    ELSE ''
                END;
            """,
            (
                shop_id,
                strain_id,
                r["base_type"],
                int(r["is_cali"]),
                int(r["is_legal"] or 0),
                r["grower"] or "",
                r["price_currency"],
                float(r["price_amount"]),
                r["price_unit"],
                float(r["package_price_amount"] or r["price_amount"]),
                float(r["package_weight_g"] or 1),
                r["notes"] or "",
                now,
                now,
                now,
            ),
        )

    discontinued_rows = conn.execute(
        """
        SELECT shop_id, strain_id, base_type, is_cali, is_legal, grower,
               price_currency, price_amount, price_unit,
               package_price_amount, package_weight_g, notes
        FROM shop_offerings
        WHERE shop_id = ?
          AND status = 'active'
          AND manual_status_lock = 0
          AND NOT EXISTS (
              SELECT 1 FROM menu_entries me
              WHERE me.shop_id = ?
                AND me.strain_id = shop_offerings.strain_id
                AND me.package_weight_g = shop_offerings.package_weight_g
                AND me.is_legal = shop_offerings.is_legal
          );
        """,
        (shop_id, shop_id),
    ).fetchall()

    for r in discontinued_rows:
        record_offering_history(
            conn,
            shop_id=int(r["shop_id"]),
            strain_id=int(r["strain_id"]),
            menu_history_id=menu_history_id,
            event_type="missing_from_latest_menu",
            status="discontinued",
            base_type=r["base_type"],
            is_cali=r["is_cali"],
            is_legal=r["is_legal"],
            grower=r["grower"] or "",
            price_currency=r["price_currency"],
            price_amount=r["price_amount"],
            price_unit=r["price_unit"],
            package_price_amount=r["package_price_amount"],
            package_weight_g=r["package_weight_g"],
            notes=r["notes"] or "",
            source="finish_menu",
            observed_at_utc=now,
        )

    conn.execute(
        """
        UPDATE shop_offerings
        SET
            status = 'discontinued',
            discontinued_reason = 'missing from latest menu',
            discontinued_since_utc = ?,
            discontinued_until_utc = '',
            updated_at = ?
        WHERE shop_id = ?
          AND status = 'active'
          AND manual_status_lock = 0
          AND NOT EXISTS (
              SELECT 1 FROM menu_entries me
              WHERE me.shop_id = ?
                AND me.strain_id = shop_offerings.strain_id
                AND me.package_weight_g = shop_offerings.package_weight_g
                AND me.is_legal = shop_offerings.is_legal
          );
        """,
        (now, now, shop_id, shop_id),
    )

    conn.commit()


def mark_menu_processed(conn: sqlite3.Connection, shop_id: int) -> None:
    """Mark menu processed so it leaves the queue."""
    conn.execute("UPDATE menus SET status = 'processed', error = '' WHERE shop_id = ?;", (shop_id,))
    conn.commit()


def set_offering_status(
    conn: sqlite3.Connection,
    shop_id: int,
    strain_id: int,
    status: str,
    reason: str = "",
    until_utc: str = "",
    lock: bool = True,
    commit: bool = True,
) -> None:
    """Manually set offering status and optional lock."""
    now = utc_now_iso()
    lock_int = 1 if bool(lock) else 0

    if status not in ("active", "discontinued"):
        raise ValueError("status must be active or discontinued")

    if status == "active":
        conn.execute(
            """
            UPDATE shop_offerings
            SET status = 'active',
                discontinued_reason = '',
                discontinued_since_utc = '',
                discontinued_until_utc = '',
                manual_status_lock = ?,
                updated_at = ?
            WHERE shop_id = ? AND strain_id = ?;
            """,
            (lock_int, now, shop_id, strain_id),
        )
    else:
        conn.execute(
            """
            UPDATE shop_offerings
            SET status = 'discontinued',
                discontinued_reason = ?,
                discontinued_since_utc = ?,
                discontinued_until_utc = ?,
                manual_status_lock = ?,
                updated_at = ?
            WHERE shop_id = ? AND strain_id = ?;
            """,
            (reason or "manual", now, until_utc or "", lock_int, now, shop_id, strain_id),
        )

    if commit:
        conn.commit()


def set_offering_status_by_id(
    conn: sqlite3.Connection,
    shop_id: int,
    offering_id: int,
    status: str,
    lock: bool = True,
    commit: bool = True,
) -> None:
    """Set one package variant without changing sibling weights."""
    if status not in ("active", "discontinued"):
        raise ValueError("status must be active or discontinued")
    now = utc_now_iso()
    if status == "active":
        conn.execute(
            """UPDATE shop_offerings SET status='active', discontinued_reason='',
               discontinued_since_utc='', discontinued_until_utc='',
               manual_status_lock=?, updated_at=? WHERE id=? AND shop_id=?;""",
            (1 if lock else 0, now, offering_id, shop_id),
        )
    else:
        conn.execute(
            """UPDATE shop_offerings SET status='discontinued',
               discontinued_reason='manual', discontinued_since_utc=?,
               discontinued_until_utc='', manual_status_lock=?, updated_at=?
               WHERE id=? AND shop_id=?;""",
            (now, 1 if lock else 0, now, offering_id, shop_id),
        )
    if commit:
        conn.commit()


# -----------------------------------------------------------------------------
# Templates (professional dark UI)
# -----------------------------------------------------------------------------

BASE_CSS = """
:root {
  --bg: #0b0f17;
  --card: #0f1724;
  --text: #e7edf5;
  --muted: #9fb0c6;
  --border: rgba(255,255,255,.08);
  --accent: #4fd1c5;
  --warn: #f6ad55;
  --good: #68d391;
  --bad: #fc8181;
}

* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0;
  font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial;
  background:
    radial-gradient(1200px 600px at 30% -10%, rgba(79,209,197,.18), transparent 60%),
    radial-gradient(900px 500px at 90% 0%, rgba(99,102,241,.14), transparent 60%),
    var(--bg);
  color: var(--text);
  height: 100vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.topbar {
  display:flex;
  gap: 12px;
  align-items:center;
  flex-wrap: wrap;
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  background: rgba(10,14,22,.85);
  backdrop-filter: blur(8px);
  flex: 0 0 auto;
}

.brand { display:flex; align-items:center; gap:10px; font-weight:800; }
.logo {
  width: 30px; height: 30px; border-radius: 10px;
  background: linear-gradient(135deg, rgba(79,209,197,.9), rgba(99,102,241,.75));
  box-shadow: 0 10px 30px rgba(0,0,0,.25);
}

.pill {
  display:inline-flex; align-items:center; gap: 6px;
  padding: 6px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: rgba(255,255,255,.04);
  color: var(--text);
  font-size: 12px;
  text-decoration: none;
}
.pill.bad  { border-color: rgba(252,129,129,.45); color: var(--bad); }
.pill.good { border-color: rgba(104,211,145,.45); color: var(--good); }
.pill.warn { border-color: rgba(246,173,85,.45); color: var(--warn); }

.container {
  display: grid;
  grid-template-columns: 1.25fr .75fr;
  gap: 14px;
  padding: 14px;
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  align-items: start;
  align-content: start;
}

.card {
  border: 1px solid var(--border);
  border-radius: 16px;
  background: linear-gradient(180deg, rgba(255,255,255,.04), rgba(255,255,255,.02));
  overflow: hidden;
}
.cardHeader {
  padding: 12px 14px;
  border-bottom: 1px solid var(--border);
  background: rgba(255,255,255,.02);
  display:flex;
  align-items:center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.cardBody { padding: 14px; }

.grid2 { display:grid; grid-template-columns: 1fr 1fr; gap: 10px; }

label { display:block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }

input:not([type=radio]):not([type=checkbox]):not([type=range]),
textarea,
select {
  width: 100%;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: rgba(5,7,10,.55);
  color: var(--text);
  outline: none;
}

textarea { min-height: 90px; resize: vertical; }
.small { font-size: 12px; color: var(--muted); }

.btnrow { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
button {
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: rgba(255,255,255,.05);
  color: var(--text);
  cursor: pointer;
}
button.primary {
  background: linear-gradient(135deg, rgba(79,209,197,.85), rgba(99,102,241,.75));
  border-color: rgba(79,209,197,.35);
}
button.ghost { background: rgba(255,255,255,.02); }
button.danger { border-color: rgba(252,129,129,.45); color: var(--bad); }

.tableWrap { overflow:auto; border-top: 1px solid var(--border); }
.tableWrap.entries {
  min-height: 180px;
  max-height: clamp(180px, calc(100vh - 320px), 72vh);
}
.tableWrap.catalogue {
  min-height: 180px;
  max-height: clamp(180px, calc(100vh - 320px), 72vh);
}
.tableWrap.browse { max-height: 70vh; }
.tableWrap.browse td { word-break: break-word; }

.viewSwitch {
  margin-bottom: 10px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: rgba(255,255,255,.02);
}

.viewSwitchGroup {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  align-items: center;
  margin-top: 8px;
}

.viewSection.is-hidden { display: none; }

.addEntryPanel {
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px;
  background: rgba(255,255,255,.015);
}

.strainNameField {
  display: block;
  width: 100%;
}

.strainNameField input {
  display: block;
  width: 100%;
}

.strainPicker { position: relative; }
.strainSuggestions {
  position: absolute;
  left: 0;
  right: 0;
  top: calc(100% + 5px);
  z-index: 30;
  max-height: 250px;
  overflow-y: auto;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: #111a29;
  box-shadow: 0 14px 35px rgba(0,0,0,.45);
}
.strainSuggestions[hidden] { display: none; }
.strainSuggestion {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 11px 12px;
  border: 0;
  border-bottom: 1px solid rgba(255,255,255,.06);
  border-radius: 0;
  background: transparent;
  text-align: left;
}
.strainSuggestion:hover {
  background: rgba(79,209,197,.17);
}
.strainSuggestion[aria-selected=true] {
  background: rgba(79,209,197,.28);
  box-shadow: inset 3px 0 0 var(--accent);
  color: #fff;
}
.strainSuggestionType { color: var(--muted); font-size: 12px; flex-shrink: 0; }
.strainPickerHelp { margin-top: 6px; }
.entryWeights { margin-top: 7px; gap: 6px; }
.entryWeights button { padding: 5px 10px; font-size: 12px; }
.entryWeights button[aria-pressed=true] { border-color: var(--accent); background: rgba(79,209,197,.14); }
.entryDefaults { margin-top: 12px; padding: 10px; border: 1px solid var(--border); border-radius: 10px; }

.entryPriceGrid {
  display: grid;
  grid-template-columns: 68px minmax(0, 1fr) minmax(100px, .8fr);
  gap: 8px;
  align-items: center;
}

.entryGrowerRow {
  margin-top: 12px;
}

.weightField {
  display: block;
  width: 100%;
  min-width: 0;
  max-width: 100%;
}

.menuPages {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.menuPage[hidden] { display: none; }

.menuPageButton.active {
  border-color: rgba(79,209,197,.65);
  color: var(--accent);
}

.entryPage {
  height: 100vh;
  overflow: hidden;
}

.entryPage .container {
  grid-template-columns: 1.25fr .75fr;
  flex: 1 1 auto;
  min-height: 0;
  overflow: hidden;
}

.menuImageCard {
  position: relative;
  min-width: 0;
}

.menuViewport {
  height: clamp(280px, calc(100vh - 280px), 70vh);
  overflow: auto;
  background: rgba(0,0,0,.35);
}

.menuViewport .menuPage {
  min-width: 100%;
  min-height: 100%;
}

.entryPage .menuViewport .menuImg {
  display: block;
  width: auto;
  max-width: 100%;
  height: auto;
  max-height: none;
  margin: 0 auto;
  object-fit: contain;
}

.entryControlsCard {
  position: sticky;
  top: 0;
  align-self: start;
  max-height: calc(100vh - 150px);
  overflow: auto;
}

.entryControlsCard > .cardHeader {
  position: sticky;
  top: 0;
  z-index: 8;
  background: rgba(15,23,36,.98);
}

.menuPageControls {
  position: static;
  justify-content: flex-end;
  padding: 10px 12px;
  border-top: 1px solid var(--border);
  background: rgba(15,23,36,.82);
}

.menuZoomDivider {
  width: 1px;
  height: 24px;
  background: var(--border);
}

table { width:100%; border-collapse: collapse; }
th, td { text-align:left; font-size: 12px; padding: 8px 8px; border-bottom: 1px solid rgba(255,255,255,.06); vertical-align: top; }
th { color: var(--muted); font-weight: 700; position: sticky; top: 0; background: rgba(10,14,22,.92); backdrop-filter: blur(6px); }

.kbd {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  padding: 2px 7px;
  border-radius: 8px;
  border: 1px solid rgba(255,255,255,.18);
  background: rgba(0,0,0,.25);
  font-size: 12px;
}

.radioGroup {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  padding: 6px 0;
}

.radioOption {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  font-size: 14px;
  color: var(--text);
  line-height: 1.2;
}

.radioOption input[type=radio],
.radioOption input[type=checkbox] {
  width: 16px;
  height: 16px;
  margin: 0;
  padding: 0;
  flex: 0 0 auto;
}

.menuImg {
  width: 100%;
  height: min(calc(100vh - 190px), 76vh);
  object-fit: contain;
  background: rgba(0,0,0,.35);
}

.msg {
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: rgba(255,255,255,.03);
}

.toast {
  position: fixed;
  right: 14px;
  top: 78px;
  z-index: 999;
  max-width: min(520px, calc(100vw - 28px));
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: rgba(15,23,36,.92);
  backdrop-filter: blur(10px);
  box-shadow: 0 18px 50px rgba(0,0,0,.35);
  font-size: 13px;
}
.toast.good { border-color: rgba(104,211,145,.45); }
.toast.bad  { border-color: rgba(252,129,129,.45); }
.toast.warn { border-color: rgba(246,173,85,.45); }

.menuGrid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.menuGrid.three { grid-template-columns: repeat(3, minmax(0, 1fr)); }
@media (max-width: 980px) { .menuGrid.three { grid-template-columns: 1fr; } }

/* Home page to-do list: what needs attention first, cleared items fade back. */
.todo { display: grid; gap: 6px; }
.todoRow {
  display: grid;
  grid-template-columns: 64px minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: rgba(255,255,255,.03);
}
.todoCount { font-size: 22px; font-weight: 800; text-align: right; color: var(--warn); font-variant-numeric: tabular-nums; }
.todoRow.info .todoCount { color: var(--muted); }
.todoLabel { font-weight: 700; }
.todoLabel .small { display: block; font-weight: 400; }
.todoRow.clear { opacity: .55; }
.todoRow.clear .todoCount { color: var(--good); }
details.card > summary { padding: 12px 14px; font-weight: 800; cursor: pointer; }
details.card > .cardBody { padding-top: 0; }
.pill.active { border-color: var(--accent); color: var(--accent); }

pre.log {
  margin: 0;
  padding: 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: rgba(0,0,0,.35);
  font-size: 12px;
  line-height: 1.4;
  max-height: 55vh;
  overflow: auto;
  white-space: pre-wrap;
}

@media (max-width: 980px) {
  .container { grid-template-columns: 1fr; }
  .menuImg { height: 60vh; }
  .menuGrid { grid-template-columns: 1fr; }
}

@media (max-width: 560px) {
  .entryPriceGrid { grid-template-columns: 70px minmax(100px, 1fr); }
  .entryPriceGrid .weightField { grid-column: 1 / -1; }
}

@media (max-height: 820px) {
  .cardBody { padding: 10px; }
  .cardHeader { padding: 10px 12px; }
  .container { padding: 10px; gap: 10px; }
  .menuImg { height: min(calc(100vh - 220px), 56vh); }
}
"""

PAGE_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Coffeeshop Menu Entry</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body class="entryPage">
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Coffeeshop Menu Entry
        <div class="small">Fast data entry · current menu → catalogue · <b>v5</b></div>
      </div>
    </div>

    <div style="display:flex; gap:10px; align-items:center; flex-wrap:wrap;">
      <select id="shopSelect" style="max-width: 420px;">
        {% for s in shop_choices %}
          <option value="{{ s['shop_id'] }}" {% if s['shop_id'] == current_shop_id %}selected{% endif %}>
            {{ s['city'] }} — {{ s['name'] }} ({{ s['status'] }})
          </option>
        {% endfor %}
      </select>
      <span class="pill">{{ city }}</span>
      <span class="pill {{ 'warn' if menu_status=='new' else 'good' }}">menu: {{ menu_status }}</span>
      <a class="pill" href="{{ url_for('queue') }}">Queue <span class="kbd">{{ new_count }}</span></a>
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('browse') }}">Browse</a>
    </div>

    <div class="pill">
      Hotkeys:
      <span class="kbd">Enter</span> Save
      <span class="kbd">N</span>/<span class="kbd">P</span> Next/Prev
      <span class="kbd">/</span> Focus
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast good">{{ message }}</div>
  {% endif %}

  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 3500);
  </script>

  <div class="container">
    <div class="card menuImageCard">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Menu image</div>
          <div class="small">{{ shop_name }}</div>
        </div>
        <div class="btnrow">
          <button class="ghost" type="button" onclick="navTo('{{ url_for('prev_shop', shop_id=shop_id) }}')">Prev</button>
          <button class="ghost" type="button" onclick="navTo('{{ url_for('next_shop', shop_id=shop_id) }}')">Next</button>
        </div>
      </div>

      <div id="menuViewport" class="menuViewport">
        <div id="menuPages">
          {% for image in menu_images %}
            <div class="menuPage" data-menu-page="{{ loop.index0 }}" {% if not loop.first %}hidden{% endif %}>
              {% if image.file_exists %}
                <img class="menuImg"
                     src="{{ url_for('serve_menu_file', shop_id=shop_id, image_index=image.position) }}"
                     alt="menu image {{ loop.index }} of {{ menu_image_count }}">
              {% else %}
                <div class="cardBody">
                  <div class="msg">
                    <div style="font-weight:800; margin-bottom:6px;">Could not display this menu image automatically.</div>
                    <div class="small">Local path: <code>{{ image.local_path }}</code></div>
                    <div class="small">Image URL: <a href="{{ image.image_url }}" target="_blank" rel="noreferrer">open</a></div>
                  </div>
                </div>
              {% endif %}
            </div>
          {% endfor %}
        </div>
      </div>
      <div class="menuPages menuPageControls" aria-label="Menu image controls">
        {% if menu_image_count > 1 %}
          <span id="menuPageStatus" class="small">Image 1 of {{ menu_image_count }}</span>
          {% for image in menu_images %}
            <button class="ghost menuPageButton {% if loop.first %}active{% endif %}" type="button"
                    data-menu-page-button="{{ loop.index0 }}" onclick="showMenuPage({{ loop.index0 }})">
              {{ loop.index }}
            </button>
          {% endfor %}
          <span class="menuZoomDivider" aria-hidden="true"></span>
        {% endif %}
        <button class="ghost" type="button" onclick="changeMenuZoom(-0.25)" aria-label="Zoom out">−</button>
        <span id="menuZoomStatus" class="small">Fit</span>
        <button class="ghost" type="button" onclick="changeMenuZoom(0.25)" aria-label="Zoom in">+</button>
        <button class="ghost" type="button" onclick="fitMenuImage()">Fit</button>
      </div>
    </div>

    <div class="card entryControlsCard">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Add entry</div>
          <div class="small">Price shown as currency/amount/{{ unit }}</div>
        </div>
        <div class="btnrow">
          <form method="post" action="{{ url_for('load_active_to_entries', shop_id=shop_id) }}"
                onsubmit="return confirm('Replace current menu entries with this shop\\'s active offerings?');"
                style="display:inline;">
            <button class="ghost" type="submit">Load active offerings</button>
          </form>
          <button class="primary" type="button" onclick="submitEntryForm();">Save</button>
          {% if finish_requires_mass_confirm %}
            <button class="danger" type="button"
                    onclick="if (confirm('Finish now will discontinue all active offerings for this shop. Continue?')) navTo('{{ url_for('finish_menu', shop_id=shop_id, allow_mass=1) }}');">
              Confirm finish all-discontinue
            </button>
          {% else %}
            <button class="ghost" type="button" onclick="navTo('{{ url_for('finish_menu', shop_id=shop_id) }}')">Finish menu</button>
          {% endif %}
          {% if not menu_entries and offerings %}
            <button class="danger" type="button"
                    onclick="if (confirm('Finish with an empty menu? This will discontinue all currently active offerings for this shop.')) navTo('{{ url_for('finish_menu', shop_id=shop_id, allow_empty=1) }}');">
              Finish empty
            </button>
          {% endif %}
        </div>
      </div>

      <div class="cardBody">
        {% if finish_requires_mass_confirm %}
          <div class="msg" style="margin-bottom:10px;">
            <b>Safety check:</b> finishing now will auto-discontinue
            <b>{{ would_auto_discontinue }}</b> active offerings.
            Verify current entries before finishing.
          </div>
        {% endif %}
        <div class="viewSwitch">
          <div class="small"><b>View</b></div>
          <div class="viewSwitchGroup" role="radiogroup" aria-label="Section view">
            <label class="radioOption"><input type="radio" name="shop_section_view" value="add" checked><span>Add entry</span></label>
            <label class="radioOption"><input type="radio" name="shop_section_view" value="catalogue"><span>Offerings status</span></label>
          </div>
        </div>

        <div id="sectionAdd" class="viewSection">
          <div id="addEntryPanel" class="addEntryPanel">
            <form id="entryForm" method="post" action="{{ url_for('add_entry', shop_id=shop_id) }}">
              <div class="strainNameField">
                <label for="strain_name">Strain name</label>
                <div class="strainPicker">
                <input id="strain_name" name="strain_name" autocomplete="off"
                       role="combobox" aria-autocomplete="list" aria-expanded="false"
                       aria-controls="strain_suggestions" aria-describedby="strain_picker_help"
                       autocapitalize="none" autocorrect="off" spellcheck="false"
                       placeholder="Start typing, e.g. am haze" required>
                <div id="strain_suggestions" class="strainSuggestions" role="listbox" aria-label="Matching strains" hidden></div>
                </div>
                <div id="strain_picker_help" class="small strainPickerHelp">↓ enters the list · ↑↓ choose · Return selects and moves to price · Esc keeps your typed name</div>
                <div id="strain_picker_status" class="small" role="status" aria-live="polite"></div>
                <div id="type_autofill_hint" class="small" style="margin-top:6px;"></div>
              </div>

              <div style="margin-top:12px;">
                <div class="btnrow" style="justify-content:space-between;">
                  <label>Type</label>
                  <label class="radioOption"><input type="checkbox" id="keep_entry_type"><span>Keep type for this section</span></label>
                </div>
                <div class="radioGroup">
                  <label class="radioOption"><input type="radio" name="base_type" value="sativa" required><span>Sativa</span></label>
                  <label class="radioOption"><input type="radio" name="base_type" value="indica" required><span>Indica</span></label>
                  <label class="radioOption"><input type="radio" name="base_type" value="hybrid" required><span>Hybrid</span></label>
                  <label class="radioOption"><input type="radio" name="base_type" value="hash" required><span>Hash</span></label>
                  <span style="width:1px; height:18px; background: rgba(255,255,255,.18); display:inline-block; margin:0 6px;"></span>
                  <label class="radioOption"><input type="checkbox" name="is_cali" value="1"><span>Cali</span></label>
                  <label class="radioOption"><input type="checkbox" name="is_legal" value="1"><span>Legal project</span></label>
                </div>
                <div class="small">Cali and Legal project apply only to this specific shop and pack option.</div>
              </div>

              <div style="margin-top:12px;">
                <label>Price and weight</label>
                <div class="entryPriceGrid">
                  <select name="price_currency" aria-label="currency">
                    <option value="€" selected>€</option>
                    <option value="£">£</option>
                    <option value="$">$</option>
                  </select>
                  <input id="package_price_amount" name="package_price_amount" inputmode="decimal" placeholder="Amount" required>
                  <input class="weightField" id="package_weight_choice" name="package_weight_choice"
                         inputmode="decimal" value="1g" aria-label="weight in grams" required>
                </div>
                <div class="btnrow entryWeights" aria-label="Quick pack sizes">
                  <button type="button" data-entry-weight="1" aria-pressed="true">1g</button>
                  <button type="button" data-entry-weight="3.5" aria-pressed="false">3.5g</button>
                  <button type="button" data-entry-weight="5" aria-pressed="false">5g</button>
                </div>
                <div id="normalised_price_hint" class="small" style="margin-top:6px;">Price per gram.</div>
              </div>

              <div class="entryGrowerRow">
                <label for="grower_custom">Grower <span class="small">(optional)</span></label>
                <input type="hidden" name="grower_choice" value="custom">
                <div class="strainPicker">
                  <input id="grower_custom" name="grower_custom" placeholder="Find a grower or type a new name"
                         autocomplete="off" autocorrect="off" spellcheck="false" role="combobox"
                         aria-autocomplete="list" aria-expanded="false" aria-controls="grower_suggestions">
                  <div id="grower_suggestions" class="strainSuggestions" role="listbox" aria-label="Matching growers" hidden></div>
                </div>
                <div id="grower_picker_status" class="small" role="status" aria-live="polite"></div>
                <div id="grower_cali_hint" class="small" aria-live="polite">Cali is ticked only for growers whose listings are mostly Cali.</div>
              </div>

              <div style="margin-top:12px;">
                <label for="notes">Notes <span class="small">(optional)</span></label>
                <input id="notes" name="notes" placeholder="e.g. top shelf, citrus, 25%">
              </div>

              <div class="entryDefaults">
                <div class="btnrow" style="justify-content:space-between;">
                  <label class="radioOption"><input type="checkbox" id="remember_entry_settings" checked><span>Keep settings for the next entry</span></label>
                  <button type="button" class="ghost" id="new_entry_section">New section</button>
                </div>
                <div id="entry_defaults_hint" class="small" style="margin-top:5px;"></div>
              </div>

              <label class="radioOption" style="margin-top:10px;">
                <input type="checkbox" name="consolidate_type" value="1">
                <span>Use this type for this strain everywhere</span>
              </label>

              <div class="btnrow" style="margin-top:10px;">
                <button class="primary" type="submit">Save entry</button>
                <button class="ghost" type="button" onclick="clearForm();">Clear</button>
                <span class="small">⌘/Ctrl+Enter saves. Names and prices start blank for the next row.</span>
              </div>
            </form>
          </div>
          <div style="margin-top:14px;">
            <div style="display:flex; align-items:baseline; justify-content: space-between; gap:10px; flex-wrap:wrap;">
              <div style="font-weight:800;">Current menu entries</div>
              <div class="small">Load active offerings, then keep/remove/edit what changed.</div>
            </div>
            <div class="btnrow" style="margin-top:8px;">
              <button class="ghost" type="button" onclick="setAllEntryChecks(true);">Select all</button>
              <button class="ghost" type="button" onclick="setAllEntryChecks(false);">Clear selection</button>
              <button class="ghost" type="button" onclick="keepSelectedEntries();">Keep selected only</button>
              <button class="danger" type="button" onclick="removeSelectedEntries();">Remove selected</button>
            </div>
            <form id="bulkKeepForm" method="post" action="{{ url_for('keep_selected_entries', shop_id=shop_id) }}" style="display:none;"></form>
            <form id="bulkRemoveForm" method="post" action="{{ url_for('delete_selected_entries', shop_id=shop_id) }}" style="display:none;"></form>
            <div id="entriesWrap" class="tableWrap entries" style="margin-top:10px;">
              <table>
                <thead>
                  <tr>
                    <th>Pick</th><th>Strain</th><th>Grower</th><th>Type</th><th>Price</th><th>Notes</th><th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {% for it in menu_entries %}
                    <tr>
                      <td><input type="checkbox" class="entryCheck" value="{{ it['entry_id'] }}" aria-label="select {{ it['strain_name'] }}"></td>
                      <td>{{ it['strain_name'] }}</td>
                      <td>{{ it['grower'] or '—' }}</td>
                      <td>{{ it['base_type'] }}{% if it['is_cali'] %} (cali){% endif %}{% if it['is_legal'] %} · legal project{% endif %}</td>
                      <td>
                        {% if it['package_weight_g'] and it['package_weight_g'] != 1 %}
                          {{ it['price_currency'] }}{{ '%.2f'|format(it['package_price_amount']) }}/{{ it['package_weight_g'] }}g pack ·
                        {% endif %}
                        {{ it['price_currency'] }}{{ '%.2f'|format(it['price_amount']) }}/{{ it['price_unit'] }}
                      </td>
                      <td>{{ it['notes'] }}</td>
                      <td>
                        <div class="btnrow">
                          <a class="pill" href="{{ url_for('edit_entry_get', shop_id=shop_id, entry_id=it['entry_id']) }}">Edit</a>
                          <form method="post"
                                action="{{ url_for('delete_entry_route', shop_id=shop_id, entry_id=it['entry_id']) }}"
                                onsubmit="return confirm('Remove this strain from current menu entries?');"
                                style="display:inline;">
                            <button class="danger" type="submit">Remove</button>
                          </form>
                        </div>
                      </td>
                    </tr>
                  {% endfor %}
                  {% if not menu_entries %}
                    <tr><td colspan="7" class="small">No entries yet.</td></tr>
                  {% endif %}
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <div id="sectionCatalogue" class="viewSection" style="margin-top:16px;">
          <div style="display:flex; align-items:baseline; justify-content: space-between; gap:10px; flex-wrap:wrap;">
            <div style="font-weight:800;">Offerings status list</div>
            <div class="small">Active stays on top. Inactive is moved to the bottom.</div>
          </div>

          <form method="post" action="{{ url_for('update_offering_statuses', shop_id=shop_id) }}">
            <div id="catalogueWrap" class="tableWrap catalogue" style="margin-top:10px;">
              <table>
                <thead>
                  <tr>
                    <th>Strain</th><th>Status</th><th>Last seen</th>
                  </tr>
                </thead>
                <tbody>
                  {% for off in offerings %}
                    <tr>
                      <td>{{ off['strain_name'] }} · {{ off['package_weight_g'] }}g{% if off['is_legal'] %} · legal project{% endif %}</td>
                      <td>
                        <div class="radioGroup">
                          <label class="radioOption">
                            <input type="radio" name="status_{{ off['offering_id'] }}" value="active"
                                   {% if off['status'] == 'active' %}checked{% endif %}>
                            <span>Active</span>
                          </label>
                          <label class="radioOption">
                            <input type="radio" name="status_{{ off['offering_id'] }}" value="discontinued"
                                   {% if off['status'] != 'active' %}checked{% endif %}>
                            <span>Inactive</span>
                          </label>
                        </div>
                        {% if off['manual_status_lock'] %}
                          <span class="pill" style="margin-top:6px;">manual lock</span>
                        {% endif %}
                        {% if off['status'] == 'discontinued' and off['discontinued_until_utc'] %}
                          <div class="small" style="margin-top:4px;">until {{ off['discontinued_until_utc'] }}</div>
                        {% endif %}
                      </td>
                      <td class="small">{{ off['last_seen_at_utc'] }}</td>
                    </tr>
                  {% endfor %}
                  {% if not offerings %}
                    <tr><td colspan="3" class="small">No offerings yet (finish a menu to create them).</td></tr>
                  {% endif %}
                </tbody>
              </table>
            </div>
            {% if offerings %}
              <div class="btnrow" style="margin-top:10px;">
                <button class="primary" type="submit">Save status changes</button>
              </div>
            {% endif %}
          </form>
        </div>

      </div>
    </div>
  </div>

<script src="{{ url_for('static', filename='strain-picker.js') }}?v=20261026-2"></script>
<script src="{{ url_for('static', filename='entry-helpers.js') }}?v=20261211"></script>
<script>
  function navTo(url) { window.location.href = url; }

  let currentMenuPage = 0;
  let menuZoom = 1;
  const menuPageCount = {{ menu_image_count }};
  const menuPageStorageKey = 'coffeeshop_menu_page_{{ shop_id }}';
  const menuZoomStorageKey = 'coffeeshop_menu_zoom_{{ shop_id }}';
  const menuScrollStoragePrefix = 'coffeeshop_menu_scroll_{{ shop_id }}_';
  const menuZoomMin = 0.5;
  const menuZoomMax = 4;

  try {
    const savedZoom = Number(localStorage.getItem(menuZoomStorageKey) || 1);
    if (Number.isFinite(savedZoom)) {
      menuZoom = Math.min(menuZoomMax, Math.max(menuZoomMin, savedZoom));
    }
  } catch (_err) {
    menuZoom = 1;
  }

  function saveMenuZoom() {
    try {
      localStorage.setItem(menuZoomStorageKey, String(menuZoom));
    } catch (_err) {
      // Storage is optional.
    }
  }

  function menuScrollStorageKey(pageIndex = currentMenuPage) {
    return `${menuScrollStoragePrefix}${pageIndex}`;
  }

  function saveMenuScroll() {
    const viewport = document.getElementById('menuViewport');
    if (!viewport) return;
    try {
      localStorage.setItem(
        menuScrollStorageKey(),
        JSON.stringify({ left: viewport.scrollLeft, top: viewport.scrollTop }),
      );
    } catch (_err) {
      // Storage is optional.
    }
  }

  function restoreMenuScroll() {
    const viewport = document.getElementById('menuViewport');
    if (!viewport) return;
    let saved = null;
    try {
      saved = JSON.parse(localStorage.getItem(menuScrollStorageKey()) || 'null');
    } catch (_err) {
      saved = null;
    }
    viewport.scrollTo({
      left: saved && Number.isFinite(saved.left) ? saved.left : 0,
      top: saved && Number.isFinite(saved.top) ? saved.top : 0,
    });
  }

  function activeMenuImage() {
    return document.querySelector('.menuPage:not([hidden]) .menuImg');
  }

  function applyMenuZoom() {
    const image = activeMenuImage();
    const viewport = document.getElementById('menuViewport');
    const zoomStatus = document.getElementById('menuZoomStatus');
    if (zoomStatus) {
      zoomStatus.textContent = menuZoom === 1 ? 'Fit' : `${Math.round(menuZoom * 100)}%`;
    }
    if (!image || !viewport) return;
    if (!image.complete || !image.naturalWidth) {
      image.addEventListener('load', () => {
        applyMenuZoom();
        restoreMenuScroll();
      }, { once: true });
      return;
    }
    const widthScale = Math.max(1, viewport.clientWidth) / image.naturalWidth;
    const heightScale = Math.max(1, viewport.clientHeight) / image.naturalHeight;
    const fitScale = Math.min(1, widthScale, heightScale);
    const fitWidth = image.naturalWidth * fitScale;
    image.style.maxWidth = 'none';
    image.style.width = `${Math.max(1, Math.round(fitWidth * menuZoom))}px`;
    image.style.height = 'auto';
  }

  function changeMenuZoom(delta) {
    menuZoom = Math.min(menuZoomMax, Math.max(menuZoomMin, menuZoom + delta));
    saveMenuZoom();
    applyMenuZoom();
  }

  function fitMenuImage() {
    menuZoom = 1;
    saveMenuZoom();
    applyMenuZoom();
    const viewport = document.getElementById('menuViewport');
    if (viewport) {
      viewport.scrollTo({ top: 0, left: 0 });
      saveMenuScroll();
    }
  }

  function showMenuPage(index, persist = true) {
    if (!menuPageCount) return;
    if (persist) saveMenuScroll();
    currentMenuPage = (index + menuPageCount) % menuPageCount;
    document.querySelectorAll('[data-menu-page]').forEach((page) => {
      page.hidden = Number(page.dataset.menuPage) !== currentMenuPage;
    });
    document.querySelectorAll('[data-menu-page-button]').forEach((button) => {
      button.classList.toggle('active', Number(button.dataset.menuPageButton) === currentMenuPage);
    });
    const status = document.getElementById('menuPageStatus');
    if (status) status.textContent = `Image ${currentMenuPage + 1} of ${menuPageCount}`;
    requestAnimationFrame(() => {
      applyMenuZoom();
      requestAnimationFrame(restoreMenuScroll);
    });
    if (persist) {
      try {
        localStorage.setItem(menuPageStorageKey, String(currentMenuPage));
      } catch (_err) {
        // Storage is optional; the image switch still works without it.
      }
    }
  }

  function changeMenuPage(delta) {
    showMenuPage(currentMenuPage + delta);
  }

  function restoreMenuPage() {
    let savedPage = 0;
    try {
      savedPage = Number(localStorage.getItem(menuPageStorageKey) || 0);
    } catch (_err) {
      savedPage = 0;
    }
    showMenuPage(Number.isInteger(savedPage) ? savedPage : 0, false);
  }

  restoreMenuPage();
  window.addEventListener('resize', applyMenuZoom);
  const menuViewport = document.getElementById('menuViewport');
  if (menuViewport) {
    let scrollSaveTimer = null;
    menuViewport.addEventListener('scroll', () => {
      clearTimeout(scrollSaveTimer);
      scrollSaveTimer = setTimeout(saveMenuScroll, 80);
    });
  }

  function clearForm() {
    const f = document.getElementById('entryForm');
    if (!f) return;
    f.reset();
    showTypeHint('');
    updateNormalisedPriceHint();
    const s = document.getElementById('strain_name');
    if (s) s.focus();
  }

  function submitEntryForm() {
    setSectionView('add', true);
    const form = document.getElementById('entryForm');
    if (!form) return;
    form.requestSubmit();
  }

  const SECTION_VIEW_KEY = 'shop_view_visible_section_v1';
  const SECTION_VIEW_VALUES = ['add', 'catalogue'];

  function normalizeSectionView(value) {
    return SECTION_VIEW_VALUES.indexOf(value) >= 0 ? value : 'add';
  }

  function getSectionViewBlocks() {
    return {
      add: document.getElementById('sectionAdd'),
      catalogue: document.getElementById('sectionCatalogue'),
    };
  }

  function getSectionViewRadios() {
    return Array.from(document.querySelectorAll('input[name="shop_section_view"]'));
  }

  function setSectionView(value, persist = true) {
    const view = normalizeSectionView(value);
    const blocks = getSectionViewBlocks();
    ['add', 'catalogue'].forEach((name) => {
      const el = blocks[name];
      if (!el) return;
      el.classList.toggle('is-hidden', name !== view);
    });

    getSectionViewRadios().forEach((radio) => {
      radio.checked = radio.value === view;
    });

    if (persist) {
      try {
        localStorage.setItem(SECTION_VIEW_KEY, view);
      } catch (_err) {
        // no-op
      }
    }
  }

  function initSectionView() {
    getSectionViewRadios().forEach((radio) => {
      radio.addEventListener('change', () => {
        if (radio.checked) setSectionView(radio.value, true);
      });
    });
    setSectionView('add', false);
  }

  initSectionView();

  function setAllEntryChecks(checked) {
    document.querySelectorAll('.entryCheck').forEach((el) => {
      el.checked = !!checked;
    });
  }

  function getSelectedEntryIds() {
    return Array.from(document.querySelectorAll('.entryCheck:checked'))
      .map((el) => el.value)
      .filter((v) => v);
  }

  function submitEntrySelection(formId, ids) {
    const form = document.getElementById(formId);
    if (!form) return;
    form.innerHTML = '';
    ids.forEach((id) => {
      const hidden = document.createElement('input');
      hidden.type = 'hidden';
      hidden.name = 'entry_ids';
      hidden.value = id;
      form.appendChild(hidden);
    });
    form.requestSubmit();
  }

  function keepSelectedEntries() {
    const selected = getSelectedEntryIds();
    if (!selected.length) {
      alert('Select at least one entry to keep.');
      return;
    }
    if (!confirm(`Keep ${selected.length} selected entr${selected.length === 1 ? 'y' : 'ies'} and remove all others from current menu entries?`)) {
      return;
    }
    submitEntrySelection('bulkKeepForm', selected);
  }

  function removeSelectedEntries() {
    const selected = getSelectedEntryIds();
    if (!selected.length) {
      alert('Select at least one entry to remove.');
      return;
    }
    if (!confirm(`Remove ${selected.length} selected entr${selected.length === 1 ? 'y' : 'ies'} from current menu entries?`)) {
      return;
    }
    submitEntrySelection('bulkRemoveForm', selected);
  }

  const shopSelect = document.getElementById('shopSelect');
  if (shopSelect) {
    shopSelect.addEventListener('change', () => {
      const id = shopSelect.value;
      if (id) navTo(`/shop/${id}`);
    });
  }

  const strain = document.getElementById('strain_name');
  const priceAmount = document.getElementById('package_price_amount');
  const packageWeightChoice = document.getElementById('package_weight_choice');
  const normalisedPriceHint = document.getElementById('normalised_price_hint');
  const typeHint = document.getElementById('type_autofill_hint');
  if (strain) strain.focus();

  function selectedPackageWeight() {
    if (!packageWeightChoice) return 1;
    const raw = packageWeightChoice.value;
    const parsed = Number(String(raw || '').trim().replace(/g\\s*$/i, '').replace(',', '.'));
    return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
  }

  function updateNormalisedPriceHint() {
    if (!normalisedPriceHint || !priceAmount) return;
    const packPrice = Number(String(priceAmount.value || '').replace(',', '.'));
    const weight = selectedPackageWeight();
    if (!Number.isFinite(packPrice) || packPrice <= 0 || weight <= 0) {
      normalisedPriceHint.textContent = 'Comparisons use the equivalent price per gram.';
      return;
    }
    normalisedPriceHint.textContent = `Comparisons use ${packPrice.toFixed(2)} / ${weight}g = ${(packPrice / weight).toFixed(2)} per g.`;
  }

  [priceAmount].filter(Boolean).forEach((el) => {
    el.addEventListener('input', updateNormalisedPriceHint);
    el.addEventListener('change', updateNormalisedPriceHint);
  });
  updateNormalisedPriceHint();

  function setBaseType(val) {
    const el = document.querySelector(`input[name="base_type"][value="${val}"]`);
    if (el) el.checked = true;
  }

  function showTypeHint(text) {
    if (!typeHint) return;
    typeHint.textContent = text || '';
  }

  function applySuggestedType(query, items) {
    const typed = (query || '').trim().toLowerCase();
    if (!typed) {
      showTypeHint('');
      return;
    }
    const exact = (items || []).find((item) => ((item.name_display || '').trim().toLowerCase() === typed));
    if (!exact || !exact.base_type) {
      showTypeHint('');
      return;
    }
    setBaseType(exact.base_type);
    showTypeHint(`Prefilled type from existing records: ${exact.base_type}.`);
  }

  document.addEventListener('keydown', (e) => {
    const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
    const isTyping = (tag === 'input' || tag === 'textarea' || tag === 'select');

    if (!isTyping && e.key === '/') {
      e.preventDefault();
      if (strain) strain.focus();
      return;
    }
    if (isTyping) return;

    const k = e.key.toLowerCase();
    if (k === 'n') { navTo("{{ url_for('next_shop', shop_id=shop_id) }}"); }
    if (k === 'p') { navTo("{{ url_for('prev_shop', shop_id=shop_id) }}"); }

    if (e.key === 'Enter') {
      const activeTag = (document.activeElement && document.activeElement.tagName)
        ? document.activeElement.tagName.toLowerCase() : '';
      if (activeTag !== 'button') {
        e.preventDefault();
        submitEntryForm();
      }
    }
  });

  if (strain && window.BudfinderEntryHelpers) {
    window.BudfinderEntryHelpers.attach({
      form: document.getElementById('entryForm'),
      shopId: {{ current_shop_id|tojson }},
      menuRevision: {{ menu_revision|tojson }},
      growers: {{ known_growers|tojson }}, growerCali: {{ grower_cali|tojson }},
      endpoint: {{ url_for('api_strain_suggest')|tojson }},
      onSuggestedType: item => applySuggestedType(item.name_display, [item]),
      onNameInput: () => showTypeHint(''),
      onPriceChange: updateNormalisedPriceHint,
    });
  }
</script>
</body>
</html>
"""

EDIT_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Edit Entry</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Edit entry
        <div class="small">{{ city }} — {{ shop_name }}</div>
      </div>
    </div>

    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('shop_view', shop_id=shop_id) }}">Back</a>
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast bad">{{ message }}</div>
  {% endif %}
  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 4500);
  </script>

  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width: 900px; margin: 0 auto;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Edit current menu entry</div>
          <div class="small">Changes apply only to this shop and pack option. Other shops keep their strain names.</div>
        </div>
      </div>

      <div class="cardBody">
        <form id="entryEditForm" method="post" action="{{ url_for('edit_entry_post', shop_id=shop_id, entry_id=entry['entry_id']) }}">
          <div class="strainNameField">
            <label for="strain_name">Strain name</label>
            <div class="strainPicker">
              <input id="strain_name" name="strain_name" value="{{ entry['strain_name'] }}" required autocomplete="off"
                     role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="strain_suggestions"
                     autocapitalize="none" autocorrect="off" spellcheck="false">
              <div id="strain_suggestions" class="strainSuggestions" role="listbox" aria-label="Matching strains" hidden></div>
            </div>
            <div id="strain_picker_status" class="small" role="status" aria-live="polite"></div>
          </div>

          <div class="grid2" style="margin-top:10px;">
            <div>
              <label>Type</label>
              <div class="radioGroup">
                <label class="radioOption"><input type="radio" name="base_type" value="sativa" {% if entry['base_type']=='sativa' %}checked{% endif %} required><span>Sativa</span></label>
                <label class="radioOption"><input type="radio" name="base_type" value="indica" {% if entry['base_type']=='indica' %}checked{% endif %} required><span>Indica</span></label>
                <label class="radioOption"><input type="radio" name="base_type" value="hybrid" {% if entry['base_type']=='hybrid' %}checked{% endif %} required><span>Hybrid</span></label>
                <label class="radioOption"><input type="radio" name="base_type" value="hash" {% if entry['base_type']=='hash' %}checked{% endif %} required><span>Hash</span></label>
                <span style="width:1px; height:18px; background: rgba(255,255,255,.18); display:inline-block; margin:0 6px;"></span>
	                <label class="radioOption"><input type="checkbox" name="is_cali" value="1" {% if entry['is_cali'] %}checked{% endif %}><span>Cali</span></label>
	                <label class="radioOption"><input type="checkbox" name="is_legal" value="1" {% if entry['is_legal'] %}checked{% endif %}><span>Legal project</span></label>
              </div>
	              <div class="small">These flags apply only to this shop and pack option.</div>
              {% if entry['base_type'] == 'kush' %}
                <div class="small">This legacy entry used “kush”. Choose one of the current types before saving.</div>
              {% endif %}
            </div>

            <div>
              <label for="grower_custom">Grower</label>
              <input type="hidden" name="grower_choice" value="custom">
              <div class="strainPicker">
                <input id="grower_custom" name="grower_custom" placeholder="Find a grower or type a new name"
                       value="{{ entry['grower'] }}" autocomplete="off" role="combobox"
                       aria-autocomplete="list" aria-expanded="false" aria-controls="grower_suggestions">
                <div id="grower_suggestions" class="strainSuggestions" role="listbox" aria-label="Matching growers" hidden></div>
              </div>
              <div id="grower_picker_status" class="small" role="status" aria-live="polite"></div>
              <div id="grower_cali_hint" class="small" aria-live="polite">Cali is ticked only for growers whose listings are mostly Cali.</div>
            </div>
          </div>

          <div class="grid2" style="margin-top:10px;">
            <div>
              <label>Entered price</label>
              <div style="display:grid; grid-template-columns: 110px 1fr; gap:10px; align-items:center;">
                <select name="price_currency" aria-label="currency">
                  <option value="€" {% if entry['price_currency']=='€' %}selected{% endif %}>€ EUR</option>
                  <option value="£" {% if entry['price_currency']=='£' %}selected{% endif %}>£ GBP</option>
                  <option value="$" {% if entry['price_currency']=='$' %}selected{% endif %}>$ USD</option>
                </select>
                <input id="package_price_amount" name="package_price_amount" inputmode="decimal" value="{{ '%.2f'|format(entry['package_price_amount']) }}" required>
              </div>
            </div>

            <div>
              <label for="package_weight_choice">Weight in grams</label>
              <input class="weightField" id="package_weight_choice" name="package_weight_choice"
                     inputmode="decimal" value="{{ entry['package_weight_g'] }}g" required>
              <div class="btnrow entryWeights" aria-label="Quick pack sizes">
                <button type="button" data-entry-weight="1" aria-pressed="false">1g</button>
                <button type="button" data-entry-weight="3.5" aria-pressed="false">3.5g</button>
                <button type="button" data-entry-weight="5" aria-pressed="false">5g</button>
              </div>
            </div>
          </div>
          <div id="normalised_price_hint" class="small" style="margin-top:6px;">Comparisons use the equivalent price per gram.</div>

          <div style="margin-top:10px;">
            <label for="notes">Notes</label>
            <textarea id="notes" name="notes">{{ entry['notes'] }}</textarea>
          </div>

          <div class="btnrow" style="margin-top:10px;">
            <button class="primary" type="submit">Save changes</button>
            <span class="small">⌘/Ctrl+Enter saves.</span>
            <a class="pill" href="{{ url_for('shop_view', shop_id=shop_id) }}">Cancel</a>
          </div>
        </form>

        <form method="post" action="{{ url_for('delete_entry_route', shop_id=shop_id, entry_id=entry['entry_id']) }}"
              onsubmit="return confirm('Delete this entry from current menu entries?');" style="margin-top:12px;">
          <button class="danger" type="submit">Delete entry</button>
        </form>

      </div>
    </div>
  </div>
  <script src="{{ url_for('static', filename='strain-picker.js') }}?v=20261026-2"></script>
  <script src="{{ url_for('static', filename='entry-helpers.js') }}?v=20261211"></script>
  <script>
    const packagePriceAmount = document.getElementById('package_price_amount');
    const packageWeightChoice = document.getElementById('package_weight_choice');
    const normalisedPriceHint = document.getElementById('normalised_price_hint');

    function selectedPackageWeight() {
      const raw = packageWeightChoice ? packageWeightChoice.value : '1';
      const parsed = Number(String(raw || '').trim().replace(/g\\s*$/i, '').replace(',', '.'));
      return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
    }

    function updateNormalisedPriceHint() {
      if (!normalisedPriceHint || !packagePriceAmount) return;
      const packPrice = Number(String(packagePriceAmount.value || '').replace(',', '.'));
      const weight = selectedPackageWeight();
      if (!Number.isFinite(packPrice) || packPrice <= 0 || weight <= 0) {
        normalisedPriceHint.textContent = 'Comparisons use the equivalent price per gram.';
        return;
      }
      normalisedPriceHint.textContent = `Comparisons use ${packPrice.toFixed(2)} / ${weight}g = ${(packPrice / weight).toFixed(2)} per g.`;
    }

    [packagePriceAmount].filter(Boolean).forEach((el) => {
      el.addEventListener('input', updateNormalisedPriceHint);
      el.addEventListener('change', updateNormalisedPriceHint);
    });
    updateNormalisedPriceHint();
    window.BudfinderEntryHelpers.attach({
      form: document.getElementById('entryEditForm'), editing: true,
      shopId: {{ shop_id|tojson }}, growers: {{ known_growers|tojson }}, growerCali: {{ grower_cali|tojson }},
      endpoint: {{ url_for('api_strain_suggest')|tojson }},
      onPriceChange: updateNormalisedPriceHint,
    });
  </script>
</body>
</html>
"""

QUEUE_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Menu Queue</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Menu queue
        <div class="small">New menus, scraper errors and menus over a year old</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('start') }}">Go to first new</a>
    </div>
  </div>

  <div style="padding: 14px; overflow:auto;">
    <div class="card" style="max-width: 1100px; margin: 0 auto;">
      <div class="cardBody">
        <div class="msg small">
          <b>new</b>: the scraper found a changed menu you haven't entered yet.
          <b>error</b>: the scraper couldn't download that shop's menu.
          <b>over a year old</b>: the newest menu the shop has posted is more than a year old, so the site
          shows it but leaves it out of comparisons. Newest problems first, then the oldest menus.
        </div>

        <div style="display:flex; gap:10px; margin-top:12px; flex-wrap:wrap; align-items:center;">
          <span class="pill warn">new: {{ counts.new }}</span>
          <span class="pill bad">error: {{ counts.error }}</span>
          <span class="pill warn">over a year old: {{ counts.old }}</span>
          <span class="pill good">up to date: {{ counts.current }}</span>
          <span style="flex:1"></span>
          <a class="pill{{ ' active' if view == 'attention' }}" href="{{ url_for('queue') }}">Needs attention ({{ counts.attention }})</a>
          <a class="pill{{ ' active' if view == 'all' }}" href="{{ url_for('queue', view='all') }}">All menus ({{ counts.all }})</a>
        </div>

        <div class="tableWrap" style="margin-top:12px; max-height: 70vh;">
          <table>
            <thead>
              <tr><th>Shop</th><th>Status</th><th>Menu dated</th><th>Age</th><th>Last checked</th></tr>
            </thead>
            <tbody>
              {% for r in rows %}
                <tr>
                  <td><a class="pill" href="{{ url_for('shop_view', shop_id=r['id']) }}">{{ r['city'] }} — {{ r['name'] }}</a></td>
                  <td>
                    {% if r['status']=='new' %}<span class="pill warn">new</span>
                    {% elif r['status']=='error' %}<span class="pill bad">error</span>
                    {% elif r['old'] %}<span class="pill warn">over a year old</span>
                    {% else %}<span class="pill good">up to date</span>{% endif %}
                  </td>
                  <td class="small">{{ r['posted'] | nice_date }}</td>
                  <td class="small">{{ r['age_days'] | menu_age }}</td>
                  <td class="small">{{ r['fetched_at_utc'] | nice_date }}</td>
                </tr>
              {% endfor %}
              {% if not rows %}
                <tr><td colspan="5" class="small">
                  {% if view == 'attention' %}Nothing needs attention: every menu is entered and under a year old.
                  {% else %}No menus found. Run the scraper first.{% endif %}
                </td></tr>
              {% endif %}
            </tbody>
          </table>
        </div>

      </div>
    </div>
  </div>
</body>
</html>
"""

PUBLISH_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Publish</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  {% if running %}<meta http-equiv="refresh" content="2">{% endif %}
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Publish to budfinder.org
        <div class="small">Uploads only what changed, release list last, then checks the live site</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
    </div>
  </div>

  {% if message %}<div id="toast" class="toast good">{{ message }}</div>{% endif %}
  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 3500);
  </script>

  <div style="padding: 14px; overflow:auto;">
    <div class="card" style="max-width: 1100px; margin: 0 auto;">
      <div class="cardBody">
        <div class="btnrow" style="align-items:center;">
          <form method="post" action="{{ url_for('publish_start') }}">
            <button class="primary" type="submit"{% if running %} disabled{% endif %}>Publish now</button>
          </form>
          {% if running %}
            <span class="pill warn">Publishing now… this page refreshes itself</span>
          {% elif last %}
            <span class="pill {{ 'good' if last.state == 'good' else 'bad' }}">{{ last.text }}</span>
            <span class="small">{{ last.when }}</span>
          {% else %}
            <span class="small">Nothing published from the admin yet.</span>
          {% endif %}
        </div>
        <div class="small" style="margin-top:10px;">
          Rebuilds the pages, uploads the files that differ from the live site and removes old pages.
          The password comes from your Mac's Keychain; if it isn't saved yet, run
          <code>python3 scripts/upload_site.py</code> once in Terminal.
        </div>
        {% if log_text %}
          <pre class="log" style="margin-top:12px;">{{ log_text }}</pre>
        {% endif %}
      </div>
    </div>
  </div>
</body>
</html>
"""

MAIN_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Coffeeshop Menu Admin</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Coffeeshop Menu Admin
        <div class="small">Check for menus · enter them · publish to budfinder.org</div>
      </div>
    </div>

    <div class="btnrow">
      <a class="pill" href="{{ url_for('queue') }}">Menu queue</a>
      <a class="pill" href="{{ url_for('start') }}">Data entry</a>
      <a class="pill{{ ' warn' if price_check_count else '' }}" href="{{ url_for('price_checks_page') }}">Price checks{% if price_check_count %} ({{ price_check_count }}){% endif %}</a>
      <a class="pill" href="{{ url_for('shop_coverage') }}">Shops</a>
      <a class="pill" href="{{ url_for('publish_page') }}">Publish</a>
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast good">{{ message }}</div>
  {% endif %}
  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 3500);
  </script>

  <div style="padding:14px; overflow:auto;">
    <div class="card">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">To do</div>
          <div class="small">What needs attention. Cleared items fade back.</div>
        </div>
      </div>
      <div class="cardBody">
        <div class="todo">
          {% for item in todo %}
            <div class="todoRow{{ ' clear' if not item.count and not item.pending }}{{ ' info' if item.info }}"{% if item.id %} id="{{ item.id }}"{% endif %}>
              <span class="todoCount" data-count>{{ '…' if item.pending else item.count }}</span>
              <span class="todoLabel">{{ item.label }}{% if item.hint %}<span class="small">{{ item.hint }}</span>{% endif %}</span>
              <a class="pill" href="{{ item.href }}">{{ item.action }}</a>
            </div>
          {% endfor %}
        </div>
      </div>
    </div>

    <div class="menuGrid three" style="margin-top:14px;">
      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">1 · Check for new menus</div>
            <div class="small">Downloads changed menus and adds them to the queue.</div>
          </div>
        </div>
        <div class="cardBody">
          <form method="post" action="{{ url_for('check_menus') }}">
            <div class="btnrow">
              <button class="primary" type="submit">Check now</button>
              <a class="pill" href="{{ url_for('queue') }}">View queue</a>
            </div>
          </form>
          {% if not shops_csv_exists or not scraper_exists %}
            <div class="small" style="margin-top:10px;"><span class="pill bad">Setup problem</span> see Technical details below.</div>
          {% endif %}
        </div>
      </div>

      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">2 · Enter menus</div>
            <div class="small">Work through new menus; finishing one exports the data.</div>
          </div>
        </div>
        <div class="cardBody">
          <div class="btnrow">
            <a class="pill" href="{{ url_for('start') }}">Start data entry</a>
            <a class="pill" href="{{ url_for('queue') }}">Open queue</a>
          </div>
          <div style="margin-top:12px; display:flex; gap:10px; flex-wrap:wrap;">
            <span class="pill warn">new: {{ menu_counts.new }}</span>
            <span class="pill bad">error: {{ menu_counts.error }}</span>
            <span class="pill good">entered: {{ menu_counts.processed }}</span>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">3 · Publish to budfinder.org</div>
            <div class="small" id="publish-summary">Comparing with the live site…</div>
          </div>
        </div>
        <div class="cardBody">
          <form method="post" action="{{ url_for('publish_start') }}">
            <div class="btnrow">
              <button class="primary" type="submit" id="publish-button">Publish now</button>
              <a class="pill" href="{{ url_for('publish_page') }}">Publishing log</a>
            </div>
          </form>
          {% if last_publish %}
            <div class="small" style="margin-top:10px;">
              <span class="pill {{ 'good' if last_publish.state == 'good' else ('warn' if last_publish.state == 'running' else 'bad') }}">{{ last_publish.text }}</span>
              {{ last_publish.when }}
            </div>
          {% endif %}
        </div>
      </div>
    </div>

    <div class="card" style="margin-top:14px;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Tools</div>
          <div class="small">Less frequent jobs. Exports also run by themselves after menu edits and scrapes.</div>
        </div>
      </div>
      <div class="cardBody">
        <div class="btnrow">
          <a class="pill" href="{{ url_for('site_updates') }}">Homepage updates ({{ db_counts.site_updates }})</a>
          <a class="pill" href="{{ url_for('growers') }}">Growers ({{ db_counts.growers }})</a>
          <a class="pill" href="{{ url_for('strain_consolidate') }}">Consolidate strains</a>
          <a class="pill" href="{{ url_for('shop_coverage') }}">Shop coverage</a>
          <a class="pill" href="{{ url_for('nationwide_shops') }}">Nationwide map</a>
          <a class="pill" href="{{ url_for('browse') }}">Browse DB</a>
          <a class="pill" href="{{ url_for('database_explorer') }}">Explorer</a>
          <form method="post" action="{{ url_for('export_json_route') }}" style="display:inline;">
            <button class="ghost" type="submit">Export JSON now</button>
          </form>
        </div>
      </div>
    </div>

    <details class="card" style="margin-top:14px;">
      <summary>Update BUD//WATCH</summary>
      <div class="cardBody">
        <div class="small" style="margin-bottom:10px;">Build the current Amsterdam menu package or send it to a connected watch.</div>
        <form method="post" action="{{ url_for('update_watch') }}">
          <label for="watch-port">Serial port (optional)</label>
          <input id="watch-port" name="port" placeholder="auto-detect, or /dev/cu.usbmodem…">
          <div class="btnrow" style="margin-top:10px;">
            <button class="ghost" type="submit" name="action" value="build">Build package</button>
            <button class="ghost" type="submit" name="action" value="dry-run">Validate upload</button>
            <button class="primary" type="submit" name="action" value="upload"
                    onclick="return confirm('Wake and connect BUD//WATCH, then upload the refreshed menus?');">
              Build + update watch
            </button>
          </div>
        </form>
        <div class="small" style="margin-top:10px;">
          Project: <code>{{ watch_dir }}</code>
          {% if not watch_ready %}<span class="pill bad" style="margin-left:6px;">not found</span>{% endif %}
        </div>
        <div class="small" style="margin-top:6px;">
          Menu and price changes upload without reflashing. Newly added shop locations are also written to
          <code>bfwatch_data.h</code> for the next firmware upload.
        </div>
      </div>
    </details>

    <details class="card" style="margin-top:14px;">
      <summary>Technical details</summary>
      <div class="cardBody">
        <div class="small">Shops CSV: <code>{{ shops_csv }}</code>
          {% if not shops_csv_exists %}<span class="pill bad" style="margin-left:6px;">missing</span>{% endif %}</div>
        <div class="small">Menu images: <code>{{ menus_dir }}</code></div>
        <div class="small">Scraper: <code>{{ scraper_path }}</code>
          {% if not scraper_exists %}<span class="pill bad" style="margin-left:6px;">missing</span>{% endif %}</div>
        <div class="small">Database: <code>{{ db_path }}</code></div>
        <div class="small">JSON export folder: <code>{{ json_export_dir }}</code></div>
        <div style="display:flex; gap:10px; flex-wrap:wrap; margin-top:10px;">
          <span class="pill">shops: {{ db_counts.shops }}</span>
          <span class="pill">menus: {{ db_counts.menus }}</span>
          <span class="pill">menu images: {{ db_counts.menu_images }}</span>
          <span class="pill">strains: {{ db_counts.strains }}</span>
          <span class="pill">menu entries: {{ db_counts.menu_entries }}</span>
          <span class="pill">offerings: {{ db_counts.shop_offerings }}</span>
          <span class="pill">menu history: {{ db_counts.menu_history }}</span>
          <span class="pill">offering history: {{ db_counts.offering_history }}</span>
        </div>
      </div>
    </details>
  </div>

  <script>
    (function () {
      const summary = document.getElementById('publish-summary');
      const row = document.getElementById('todo-publish');
      const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
      fetch('{{ url_for('publish_status_json') }}').then(response => response.json()).then(status => {
        let text;
        let count = 0;
        if (status.running) {
          text = 'Publishing now…';
        } else if (status.error) {
          text = status.error;
        } else if (status.up_to_date) {
          text = 'The live site is up to date.';
        } else {
          count = (status.changes || 0) + (status.deletions || 0);
          text = count
            ? `${plural(status.changes, 'file')} changed since the last upload` +
              (status.deletions ? `, ${plural(status.deletions, 'old page')} to remove` : '') + '.'
            : 'Only the release list needs updating.';
          count = count || 1;
        }
        summary.textContent = text;
        if (row) {
          row.querySelector('[data-count]').textContent = status.error ? '?' : count;
          row.classList.toggle('clear', !status.error && !count && !status.running);
        }
      }).catch(() => {
        summary.textContent = "Couldn't check the live site.";
        if (row) row.querySelector('[data-count]').textContent = '?';
      });
    })();
  </script>
</body>
</html>
"""

GROWERS_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Manage Growers</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Manage growers
        <div class="small">The grower list used by add and edit forms</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('start') }}">Data entry</a>
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast {{ message_kind }}">{{ message }}</div>
  {% endif %}

  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width:760px; margin:0 auto;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Grower list</div>
          <div class="small">Removing a grower hides it from future dropdowns; existing menu records keep their saved label.</div>
        </div>
        <span class="pill">{{ growers|length }} total</span>
      </div>
      <div class="cardBody">
        <form method="post" action="{{ url_for('add_grower') }}">
          <label for="grower_name">Add grower</label>
          <div style="display:grid; grid-template-columns:1fr auto; gap:10px;">
            <input id="grower_name" name="grower_name" autocomplete="off" placeholder="Grower name" required>
            <button class="primary" type="submit">Add</button>
          </div>
        </form>
      </div>
      <div class="tableWrap">
        <table>
          <thead><tr><th>Grower</th><th>Used by</th><th>Action</th></tr></thead>
          <tbody>
            {% for grower in growers %}
              <tr>
                <td>{{ grower.name }}</td>
                <td class="small">{{ grower.usage_count }} current record{{ '' if grower.usage_count == 1 else 's' }}</td>
                <td>
                  <form method="post" action="{{ url_for('delete_grower', grower_id=grower.id) }}"
                        onsubmit='return confirm({{ ("Remove " ~ grower.name ~ " from the grower dropdown? Existing records will not be changed.")|tojson }});'>
                    <button class="danger" type="submit">Remove</button>
                  </form>
                </td>
              </tr>
            {% endfor %}
            {% if not growers %}
              <tr><td colspan="3" class="small">No growers configured. You can still enter a one-off grower using “Other grower”.</td></tr>
            {% endif %}
          </tbody>
        </table>
      </div>
    </div>
  </div>
  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 4200);
    const growerName = document.getElementById('grower_name');
    if (growerName) growerName.focus();
  </script>
</body>
</html>
"""

PRICE_CHECKS_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Price checks</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand"><div class="logo"></div><div>Price checks<div class="small">Prices that are probably typos. The website still shows them on the shop's menu, but leaves them out of lowest and typical prices.</div></div></div>
    <div class="btnrow"><a class="pill" href="{{ url_for('main_menu') }}">Main menu</a></div>
  </div>
  {% if message %}<div id="toast" class="toast good">{{ message }}</div>{% endif %}
  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width:1100px; margin:0 auto;">
      <div class="cardHeader"><div>
        <b>{{ rows|length }} price{{ '' if rows|length == 1 else 's' }} to check</b>
        <div class="small">From the export of {{ exported or 'unknown date' }}. Fix a typo by editing the entry on the shop's menu page; the next export clears the flag. If a price is real, mark it correct.</div>
        <div class="small">Rules: {{ rules|join(' · ') }}.</div>
      </div></div>
      <div class="tableWrap">
        <table>
          <thead><tr><th>Shop</th><th>Strain</th><th>Price</th><th>Why it was flagged</th><th>Actions</th></tr></thead>
          <tbody>
          {% for r in rows %}
            <tr>
              <td><b>{{ r.shop_name }}</b><div class="small">{{ r.shop_city }}</div></td>
              <td>{{ r.strain_name }}{% if r.is_legal %}<div class="small">Legal project</div>{% endif %}</td>
              <td>€{{ '%.2f'|format(r.price_amount) }}/g<div class="small">€{{ '%.2f'|format(r.package_price_amount) }} for {{ '%g'|format(r.package_weight_g) }}g</div></td>
              <td class="small">{{ r.reason_text }}</td>
              <td><div class="btnrow">
                <a class="pill" href="{{ url_for('shop_view', shop_id=r.shop_id) }}">Open menu</a>
                <form method="post" action="{{ url_for('confirm_price_check') }}">
                  <input type="hidden" name="shop_id" value="{{ r.shop_id }}">
                  <input type="hidden" name="strain_id" value="{{ r.strain_id }}">
                  <input type="hidden" name="package_weight_g" value="{{ r.package_weight_g }}">
                  <input type="hidden" name="is_legal" value="{{ r.is_legal }}">
                  <input type="hidden" name="price_amount" value="{{ r.price_amount }}">
                  <button class="ghost" type="submit">Price is correct</button>
                </form>
              </div></td>
            </tr>
          {% endfor %}
          {% if not rows %}<tr><td colspan="5" class="small">No prices need checking.</td></tr>{% endif %}
          </tbody>
        </table>
      </div>
    </div>
    {% if confirmations %}
    <div class="card" style="max-width:1100px; margin:14px auto 0;">
      <div class="cardHeader"><div><b>Prices marked correct</b><div class="small">These stay unflagged until the price changes.</div></div></div>
      <div class="tableWrap">
        <table>
          <thead><tr><th>Shop</th><th>Strain</th><th>Price</th><th>Confirmed</th><th></th></tr></thead>
          <tbody>
          {% for r in confirmations %}
            <tr>
              <td><b>{{ r.shop_name or ('Shop ' ~ r.shop_id) }}</b><div class="small">{{ r.shop_city or '' }}</div></td>
              <td>{{ r.strain_name or ('Strain ' ~ r.strain_id) }}</td>
              <td>€{{ '%.2f'|format(r.price_amount) }}/g<div class="small">{{ '%g'|format(r.package_weight_g) }}g pack</div></td>
              <td class="small">{{ r.confirmed_at_utc }}</td>
              <td>
                <form method="post" action="{{ url_for('undo_price_check') }}">
                  <input type="hidden" name="shop_id" value="{{ r.shop_id }}">
                  <input type="hidden" name="strain_id" value="{{ r.strain_id }}">
                  <input type="hidden" name="package_weight_g" value="{{ r.package_weight_g }}">
                  <input type="hidden" name="is_legal" value="{{ r.is_legal }}">
                  <button class="ghost" type="submit">Undo</button>
                </form>
              </td>
            </tr>
          {% endfor %}
          </tbody>
        </table>
      </div>
    </div>
    {% endif %}
  </div>
</body>
</html>
"""


UPDATES_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Homepage Updates</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand"><div class="logo"></div><div>Homepage updates<div class="small">News, useful finds, new areas, and feature notes</div></div></div>
    <div class="btnrow"><a class="pill" href="{{ url_for('main_menu') }}">Main menu</a></div>
  </div>
  {% if message %}<div id="toast" class="toast {{ message_kind }}">{{ message }}</div>{% endif %}
  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width:980px; margin:0 auto;">
      <div class="cardHeader"><div><b>Publish an update</b><div class="small">Published entries appear on the public homepage after JSON export.</div></div></div>
      <div class="cardBody">
        <form method="post" action="{{ url_for('add_site_update') }}">
          <div class="grid2">
            <div><label for="update_title">Title</label><input id="update_title" name="title" maxlength="140" required></div>
            <div><label for="update_category">Label</label><select id="update_category" name="category"><option>News</option><option>New area</option><option>New feature</option><option>Setting</option><option>Worth a look</option></select></div>
          </div>
          <div style="margin-top:10px;"><label for="update_body">Message</label><textarea id="update_body" name="body" rows="4" maxlength="1200" required></textarea></div>
          <div class="grid2" style="margin-top:10px;">
            <div><label for="update_link">Optional link</label><input id="update_link" name="link_url" placeholder="https://… or map.html?…"></div>
            <div><label for="update_link_label">Link label</label><input id="update_link_label" name="link_label" maxlength="60" placeholder="Read more"></div>
          </div>
          <label class="radioOption" style="margin-top:10px;"><input type="checkbox" name="is_published" value="1" checked><span>Publish immediately</span></label>
          <div class="btnrow" style="margin-top:12px;"><button class="primary" type="submit">Save update</button></div>
        </form>
      </div>
      <div class="tableWrap">
        <table>
          <thead><tr><th>Update</th><th>Published</th><th>Actions</th></tr></thead>
          <tbody>
          {% for item in updates %}
            <tr>
              <td><b>{{ item.title }}</b><div class="small">{{ item.category }} · {{ item.published_at_utc }}</div><div style="margin-top:5px;">{{ item.body }}</div></td>
              <td><span class="pill {{ 'good' if item.is_published else 'warn' }}">{{ 'live' if item.is_published else 'draft' }}</span></td>
              <td><div class="btnrow">
                <form method="post" action="{{ url_for('toggle_site_update', update_id=item.id) }}"><button class="ghost" type="submit">{{ 'Unpublish' if item.is_published else 'Publish' }}</button></form>
                <form method="post" action="{{ url_for('delete_site_update', update_id=item.id) }}" onsubmit="return confirm('Delete this homepage update?');"><button class="danger" type="submit">Delete</button></form>
              </div></td>
            </tr>
          {% endfor %}
          {% if not updates %}<tr><td colspan="3" class="small">No updates yet.</td></tr>{% endif %}
          </tbody>
        </table>
      </div>
    </div>
  </div>
  <script>const toast=document.getElementById('toast');if(toast)setTimeout(()=>toast.style.display='none',4200);document.getElementById('update_title')?.focus();</script>
</body>
</html>
"""

NATIONWIDE_SHOPS_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Nationwide coffeeshops</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
  <style>
    .locationPage { padding:14px; overflow:auto; }
    .locationShell { max-width:1180px; margin:0 auto; display:grid; gap:14px; }
    .locationFormGrid {
      display:grid;
      grid-template-columns:repeat(4, minmax(0, 1fr));
      gap:10px;
      align-items:end;
    }
    .locationSpan2 { grid-column:span 2; }
    .locationSpan4 { grid-column:1 / -1; }
    .locationList { display:grid; gap:10px; }
    .locationItem {
      min-width:0;
      border:1px solid var(--border);
      border-radius:14px;
      background:rgba(255,255,255,.02);
      overflow:hidden;
    }
    .locationSummary {
      display:grid;
      grid-template-columns:minmax(180px, 1.2fr) minmax(140px, .8fr) auto;
      gap:12px;
      align-items:center;
      padding:12px 14px;
      cursor:pointer;
      list-style:none;
    }
    .locationSummary::-webkit-details-marker { display:none; }
    .locationSummary > * { min-width:0; }
    .locationName, .locationMeta { overflow-wrap:anywhere; }
    .locationState { display:flex; gap:8px; justify-content:flex-end; flex-wrap:wrap; }
    .locationEditor { border-top:1px solid var(--border); padding:14px; }
    .locationHint { margin-top:8px; overflow-wrap:anywhere; }
    @media (max-width:850px) {
      .locationFormGrid { grid-template-columns:repeat(2, minmax(0, 1fr)); }
      .locationSummary { grid-template-columns:minmax(0, 1fr) auto; }
      .locationMeta { grid-column:1 / -1; grid-row:2; }
    }
    @media (max-width:560px) {
      .locationPage { padding:10px; }
      .locationFormGrid { grid-template-columns:1fr; }
      .locationSpan2, .locationSpan4 { grid-column:auto; }
      .locationSummary { grid-template-columns:minmax(0, 1fr); }
      .locationMeta { grid-column:auto; grid-row:auto; }
      .locationState { justify-content:flex-start; }
    }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Nationwide coffeeshops
        <div class="small">Add, edit, remove, and restore live map venues</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('shop_coverage') }}">Menu coverage</a>
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast {{ message_kind }}">{{ message }}</div>
  {% endif %}

  <main class="locationPage">
    <div class="locationShell">
      <section class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Turn on a catalogue shop</div>
            <div class="small">Choose an active shop from <code>csd.csv</code>, then add its map details.</div>
          </div>
          <div class="btnrow">
            <span class="pill good">{{ open_count }} live</span>
            <span class="pill warn">{{ closed_count }} removed</span>
            <span class="pill">{{ city_options|length }} towns</span>
          </div>
        </div>
        <div class="cardBody">
          {% if catalog_candidates %}
          <form method="post" action="{{ url_for('add_nationwide_shop') }}">
            <div class="locationFormGrid">
              <div class="locationSpan4">
                <label for="new-shop-catalog">Catalogue shop</label>
                <select id="new-shop-catalog" name="shop_url" required>
                  <option value="">Choose a shop not yet on the nationwide map…</option>
                  {% for shop in catalog_candidates %}
                    <option value="{{ shop.shop_url }}" data-name="{{ shop.name }}" data-city="{{ shop.city }}" data-address="{{ shop.address }}">{{ shop.city }} — {{ shop.name }}</option>
                  {% endfor %}
                </select>
                <div id="catalog-shop-detail" class="small locationHint">{{ catalog_candidates|length }} active catalogue shops are ready to turn on.</div>
              </div>
              <div><label for="new-shop-province">Province</label><input id="new-shop-province" name="province" placeholder="Filled from known town" autocomplete="address-level1"></div>
              <div><label for="new-shop-lat">Latitude</label><input id="new-shop-lat" name="lat" inputmode="decimal" placeholder="52.37204" required></div>
              <div><label for="new-shop-lng">Longitude</label><input id="new-shop-lng" name="lng" inputmode="decimal" placeholder="4.89125" required></div>
              <div><label for="new-shop-logo">Picture filename</label><input id="new-shop-logo" name="logo" placeholder="shop_logo.png"></div>
              <div><label for="new-shop-postcode">Postcode (optional)</label><input id="new-shop-postcode" name="postcode" autocomplete="postal-code"></div>
              <div><button class="primary" type="submit">Add to live map</button></div>
            </div>
          </form>
          <div class="small locationHint">
            Name, town, address, website, and stable link key come from <code>csd.csv</code>. Put picture files in <code>images/logos/</code>.
            Enter the province only when this is the first mapped shop in a new town.
          </div>
          {% else %}
          <div class="msg small">
            Every active shop in <code>csd.csv</code> is already represented on the nationwide map.
            Add or activate a shop in <code>csd.csv</code> and it will appear here automatically, ready for coordinates and a picture.
          </div>
          {% endif %}
        </div>
      </section>

      <section class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Manage nationwide list</div>
            <div class="small">Open a shop to change its details. Removed shops can be restored.</div>
          </div>
        </div>
        <div class="cardBody">
          <form method="get" action="{{ url_for('nationwide_shops') }}">
            <div style="display:grid; grid-template-columns:minmax(0, 1fr) auto; gap:10px;">
              <input name="q" value="{{ q }}" placeholder="Search shop, town, province, postcode, or ID" aria-label="Search nationwide coffeeshops">
              <button class="primary" type="submit">Search</button>
            </div>
          </form>

          <div class="locationList" style="margin-top:12px;">
            {% for row in shop_rows %}
              <details class="locationItem">
                <summary class="locationSummary">
                  <div class="locationName">
                    <div style="font-weight:800;">{{ row.name }}</div>
                    <div class="small">{{ row.shop_key }}</div>
                  </div>
                  <div class="locationMeta">
                    <div>{{ row.city }}{% if row.province %}, {{ row.province }}{% endif %}</div>
                    <div class="small">{{ row.lat }}, {{ row.lng }}</div>
                  </div>
                  <div class="locationState">
                    <span class="pill {{ 'good' if row.is_open else 'warn' }}">{{ 'live' if row.is_open else 'removed' }}</span>
                    {% if row.logo and not row.logo_exists %}<span class="pill bad">picture missing</span>{% endif %}
                    <span class="pill">Edit</span>
                  </div>
                </summary>
                <div class="locationEditor">
                  <form method="post" action="{{ url_for('edit_nationwide_shop', shop_key=row.shop_key) }}">
                    <input type="hidden" name="q" value="{{ q }}">
                    <div class="locationFormGrid">
                      <div class="locationSpan2"><label>Shop name</label><input name="name" value="{{ row.name }}" required {% if row.catalog_linked %}readonly{% endif %}></div>
                      <div><label>Town or city</label><input name="city" value="{{ row.city }}" required {% if row.catalog_linked %}readonly{% endif %}></div>
                      <div><label>Province</label><input name="province" value="{{ row.province }}" required></div>
                      <div><label>Latitude</label><input name="lat" value="{{ row.lat }}" inputmode="decimal" required></div>
                      <div><label>Longitude</label><input name="lng" value="{{ row.lng }}" inputmode="decimal" required></div>
                      <div class="locationSpan2"><label>Picture filename</label><input name="logo" value="{{ row.logo }}" placeholder="shop_logo.png"></div>
                      <div class="locationSpan2"><label>Address</label><input name="address" value="{{ row.address }}"></div>
                      <div><label>Postcode</label><input name="postcode" value="{{ row.postcode }}"></div>
                      <div class="locationSpan2"><label>Website or menu link</label><input name="website" type="url" value="{{ row.website }}" {% if row.catalog_linked %}readonly{% endif %}></div>
                      <div><button class="primary" type="submit">Save changes</button></div>
                    </div>
                  </form>
                  <div class="btnrow" style="margin-top:12px;">
                    <form method="post" action="{{ url_for('set_nationwide_shop_status', shop_key=row.shop_key) }}" onsubmit="return confirm('{{ 'Restore this shop to the live map?' if not row.is_open else 'Remove this shop from the live map? Its row and stable ID will be kept.' }}');">
                      <input type="hidden" name="q" value="{{ q }}">
                      <input type="hidden" name="action" value="{{ 'reopen' if not row.is_open else 'close' }}">
                      <button class="{{ 'ghost' if not row.is_open else 'danger' }}" type="submit">{{ 'Restore to live map' if not row.is_open else 'Remove from live map' }}</button>
                    </form>
                    {% if row.logo %}<span class="small">Expected picture: <code>images/logos/{{ row.logo }}</code></span>{% endif %}
                  </div>
                </div>
              </details>
            {% endfor %}
            {% if not shop_rows %}<div class="msg small">No nationwide shops match that search.</div>{% endif %}
          </div>
        </div>
      </section>
    </div>
  </main>
  <script>
    const toast=document.getElementById('toast');if(toast)setTimeout(()=>toast.style.display='none',4200);
    const catalogSelect=document.getElementById('new-shop-catalog');
    const catalogDetail=document.getElementById('catalog-shop-detail');
    function showCatalogShop(){
      if(!catalogSelect||!catalogDetail)return;
      const option=catalogSelect.options[catalogSelect.selectedIndex];
      catalogDetail.textContent=option&&option.value
        ? `${option.dataset.name} · ${option.dataset.city}${option.dataset.address ? ` · ${option.dataset.address}` : ''}`
        : '{{ catalog_candidates|length }} active catalogue shops are ready to turn on.';
    }
    catalogSelect?.addEventListener('change',showCatalogShop);
  </script>
</body>
</html>
"""

SHOP_COVERAGE_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Shop Coverage</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Shop coverage
        <div class="small">Catalog status · closures · map reconciliation</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('nationwide_shops') }}">Nationwide map</a>
      <a class="pill" href="{{ url_for('queue') }}">Menu queue</a>
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast {{ message_kind }}">{{ message }}</div>
  {% endif %}
  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 4200);
  </script>

  <div style="padding:14px; overflow:auto;">
    <div class="menuGrid">
      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Current coverage</div>
            <div class="small">Closed shops are preserved, but removed from the live route.</div>
          </div>
        </div>
        <div class="cardBody">
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            <span class="pill good">active catalog: {{ coverage.active_catalog|length }}</span>
            <span class="pill">closed catalog: {{ coverage.closed_catalog|length }}</span>
            <span class="pill good">open map: {{ coverage.open_map|length }}</span>
            <span class="pill warn">closed map: {{ coverage.closed_map|length }}</span>
            <span class="pill bad">missing markers: {{ coverage.active_missing_from_map|length }}</span>
            <span class="pill warn">map-only open: {{ coverage.open_map_not_active|length }}</span>
          </div>
          <div class="small" style="margin-top:10px;">
            Coverage compares <code>csd.csv</code> with the nationwide <code>coffeeshops.csv</code> used by the public map.
            Stable shop key is matched first, with catalogue URL as a fallback.
          </div>
          <div class="btnrow" style="margin-top:12px;"><a class="pill" href="{{ url_for('nationwide_shops') }}">Manage nationwide map</a></div>
        </div>
      </div>

      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Find a catalog shop</div>
            <div class="small">Toggle live visibility or closure without editing <code>csd.csv</code>.</div>
          </div>
        </div>
        <div class="cardBody">
          <form method="get" action="{{ url_for('shop_coverage') }}">
            <div style="display:grid; grid-template-columns: 1fr auto; gap:10px;">
              <input name="q" value="{{ q }}" placeholder="Search name, city, or URL">
              <button class="primary" type="submit">Search</button>
            </div>
          </form>

          <div class="tableWrap" style="margin-top:12px; max-height: 360px;">
            <table>
              <thead>
                <tr><th>Shop</th><th>State</th><th>Actions</th></tr>
              </thead>
              <tbody>
                {% for row in catalog_matches %}
                  <tr>
                    <td>
                      <div>{{ row.name }}</div>
                      <div class="small">{{ row.city }}</div>
                    </td>
                    <td>
                      {% if row.is_closed %}
                        <span class="pill warn">closed</span>
                      {% elif row.show_in_admin %}
                        <span class="pill good">active</span>
                      {% else %}
                        <span class="pill">hidden</span>
                      {% endif %}
                    </td>
                    <td>
                      <div class="btnrow">
                        <form method="post" action="{{ url_for('catalog_shop_status') }}">
                          <input type="hidden" name="shop_url" value="{{ row.shop_url }}">
                          <input type="hidden" name="action" value="{{ 'reopen' if row.is_closed else 'close' }}">
                          <button class="{{ 'ghost' if row.is_closed else 'danger' }}" type="submit">
                            {{ 'Reopen' if row.is_closed else 'Mark closed' }}
                          </button>
                        </form>
                        {% if not row.is_closed %}
                          <form method="post" action="{{ url_for('catalog_shop_status') }}">
                            <input type="hidden" name="shop_url" value="{{ row.shop_url }}">
                            <input type="hidden" name="action" value="{{ 'hide' if row.show_in_admin else 'activate' }}">
                            <button class="ghost" type="submit">
                              {{ 'Hide' if row.show_in_admin else 'Activate' }}
                            </button>
                          </form>
                        {% endif %}
                      </div>
                    </td>
                  </tr>
                {% endfor %}
                {% if not catalog_matches %}
                  <tr><td colspan="3" class="small">No catalog shops match that search.</td></tr>
                {% endif %}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Active shops missing from the map</div>
            <div class="small">Add a live marker with coordinates; the app fills the rest.</div>
          </div>
        </div>
        <div class="cardBody">
          <div class="tableWrap" style="max-height: 520px;">
            <table>
              <thead>
                <tr><th>Shop</th><th>Add to map</th></tr>
              </thead>
              <tbody>
                {% for row in coverage.active_missing_from_map %}
                  <tr>
                    <td>
                      <div>{{ row.name }}</div>
                      <div class="small">{{ row.city }}</div>
                    </td>
                    <td style="min-width:360px;">
                      {% if row.map_shop_key %}
                      <form method="post" action="{{ url_for('set_nationwide_shop_status', shop_key=row.map_shop_key) }}">
                        <input type="hidden" name="action" value="reopen">
                        <button class="primary" type="submit">Restore to live map</button>
                      </form>
                      {% else %}
                      <form method="post" action="{{ url_for('add_nationwide_shop') }}">
                        <input type="hidden" name="shop_url" value="{{ row.shop_url }}">
                        <div style="display:grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap:8px;">
                          <input name="lat" inputmode="decimal" placeholder="latitude" aria-label="Latitude" required>
                          <input name="lng" inputmode="decimal" placeholder="longitude" aria-label="Longitude" required>
                          <input name="province" placeholder="province if new town" aria-label="Province">
                          <input name="logo" placeholder="picture filename" aria-label="Picture filename">
                          <input name="postcode" placeholder="postcode optional" aria-label="Postcode">
                          <button class="primary" type="submit">Add to live map</button>
                        </div>
                      </form>
                      {% endif %}
                      <div class="btnrow" style="margin-top:8px;">
                        <form method="post" action="{{ url_for('catalog_shop_status') }}">
                          <input type="hidden" name="shop_url" value="{{ row.shop_url }}">
                          <input type="hidden" name="action" value="close">
                          <button class="danger" type="submit">Mark closed instead</button>
                        </form>
                        <form method="post" action="{{ url_for('catalog_shop_status') }}">
                          <input type="hidden" name="shop_url" value="{{ row.shop_url }}">
                          <input type="hidden" name="action" value="hide">
                          <button class="ghost" type="submit">Hide from live catalog</button>
                        </form>
                      </div>
                    </td>
                  </tr>
                {% endfor %}
                {% if not coverage.active_missing_from_map %}
                  <tr><td colspan="2" class="small">Every active catalog shop has a live map marker.</td></tr>
                {% endif %}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Open map shops not active in the catalog</div>
            <div class="small">These nationwide markers are hidden, closed, or absent in <code>csd.csv</code>.</div>
          </div>
        </div>
        <div class="cardBody">
          <div class="tableWrap" style="max-height: 360px;">
            <table>
              <thead>
                <tr><th>Shop</th><th>Map</th><th>Action</th></tr>
              </thead>
              <tbody>
                {% for row in coverage.open_map_not_active %}
                  <tr>
                    <td>{{ row.name }}</td>
                    <td class="small">{{ row.map_city }}</td>
                    <td>
                      <div class="btnrow">
                        {% if row.catalog_shop_url and not row.catalog_is_closed and not row.catalog_show_in_admin %}
                          <form method="post" action="{{ url_for('catalog_shop_status') }}">
                            <input type="hidden" name="shop_url" value="{{ row.catalog_shop_url }}">
                            <input type="hidden" name="action" value="activate">
                            <button class="ghost" type="submit">Activate catalog</button>
                          </form>
                        {% elif row.catalog_shop_url and row.catalog_is_closed %}
                          <form method="post" action="{{ url_for('catalog_shop_status') }}">
                            <input type="hidden" name="shop_url" value="{{ row.catalog_shop_url }}">
                            <input type="hidden" name="action" value="reopen">
                            <button class="ghost" type="submit">Reopen catalog</button>
                          </form>
                        {% elif not row.catalog_shop_url %}
                          <span class="pill warn">not in csd.csv</span>
                        {% endif %}
                        <form method="post" action="{{ url_for('set_nationwide_shop_status', shop_key=row.shop_key) }}">
                          <input type="hidden" name="action" value="close">
                          <button class="danger" type="submit">Remove from live map</button>
                        </form>
                      </div>
                    </td>
                  </tr>
                {% endfor %}
                {% if not coverage.open_map_not_active %}
                  <tr><td colspan="3" class="small">No open map-only shops remain.</td></tr>
                {% endif %}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="cardHeader">
          <div>
            <div style="font-weight:800;">Closed map shops</div>
            <div class="small">Preserved history, hidden from the live route.</div>
          </div>
        </div>
        <div class="cardBody">
          <div class="tableWrap" style="max-height: 280px;">
            <table>
              <thead>
                <tr><th>Shop</th><th>Map</th><th>Action</th></tr>
              </thead>
              <tbody>
                {% for row in coverage.closed_map %}
                  <tr>
                    <td>{{ row.name }}</td>
                    <td class="small">{{ row.map_city }}</td>
                    <td>
                      <form method="post" action="{{ url_for('set_nationwide_shop_status', shop_key=row.shop_key) }}">
                        <input type="hidden" name="action" value="reopen">
                        <button class="ghost" type="submit">Restore to live map</button>
                      </form>
                    </td>
                  </tr>
                {% endfor %}
                {% if not coverage.closed_map %}
                  <tr><td colspan="3" class="small">No closed map shops recorded.</td></tr>
                {% endif %}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  </div>
</body>
</html>
"""

WATCH_UPDATE_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>BUD//WATCH update</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        BUD//WATCH update
        <div class="small">Current Budfinder database → watch menu package</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('shop_coverage') }}">Shop coverage</a>
    </div>
  </div>
  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width:980px; margin:0 auto;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">{{ 'Completed' if result.ok else 'Update failed' }}</div>
          <div class="small">Stage: {{ result.stage }} · {{ '%.1f'|format(result.duration_s or 0) }}s</div>
        </div>
        <span class="pill {{ 'good' if result.ok else 'bad' }}">
          {{ 'watch updated' if result.uploaded else ('validated' if result.dry_run and result.ok else ('package ready' if result.ok else 'failed')) }}
        </span>
      </div>
      <div class="cardBody">
        <div class="small">Project: <code>{{ watch_dir }}</code></div>
        {% if result.stdout %}
          <label style="margin-top:14px;">Output</label>
          <pre style="white-space:pre-wrap; overflow:auto;">{{ result.stdout }}</pre>
        {% endif %}
        {% if result.stderr %}
          <label style="margin-top:14px;">Errors / warnings</label>
          <pre style="white-space:pre-wrap; overflow:auto; color:var(--bad);">{{ result.stderr }}</pre>
        {% endif %}
      </div>
    </div>
  </div>
</body>
</html>
"""

CHECK_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Menu Check Results</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Menu check results
        <div class="small">Scrape update + downloads</div>
      </div>
    </div>

    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('queue') }}">Menu queue</a>
      <a class="pill" href="{{ url_for('start') }}">Go to first new</a>
      <a class="pill" href="{{ url_for('strain_consolidate') }}">Consolidate strains</a>
    </div>
  </div>

  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width: 1100px; margin: 0 auto;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Run summary</div>
          <div class="small">Duration: {{ '%.1f'|format(result.duration_s or 0) }}s</div>
        </div>
        <div>
          {% if result.ok %}
            <span class="pill good">completed</span>
          {% else %}
            <span class="pill bad">failed{% if result.returncode is not none %} (code {{ result.returncode }}){% endif %}</span>
          {% endif %}
        </div>
      </div>
      <div class="cardBody">
        <div style="display:flex; gap:10px; flex-wrap:wrap;">
          <span class="pill warn">new: {{ result.summary.new }}</span>
          <span class="pill">unchanged: {{ result.summary.unchanged }}</span>
          <span class="pill bad">errors: {{ result.summary.errors }}</span>
          <span class="pill">queue new: {{ menu_counts.new }}</span>
        </div>

        <div class="small" style="margin-top:10px;">
          Shops CSV: <code>{{ shops_csv }}</code>
        </div>
        <div class="small">
          Images folder: <code>{{ menus_dir }}</code>
        </div>
        <div class="small">
          DB path: <code>{{ db_path }}</code>
        </div>
        {% if result.backup_path %}
          <div class="small">
            Pre-scrape backup: <code>{{ result.backup_path }}</code>
          </div>
        {% endif %}

        {% if result.stderr %}
          <div class="msg" style="margin-top:12px;">
            <div style="font-weight:800; margin-bottom:6px;">Errors / warnings</div>
            <pre class="log">{{ result.stderr }}</pre>
          </div>
        {% endif %}

        <div style="margin-top:12px;">
          <div style="font-weight:800; margin-bottom:6px;">Output</div>
          <pre class="log">{{ result.stdout or '(no output)' }}</pre>
        </div>
      </div>
    </div>
  </div>
</body>
</html>
"""

BROWSE_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Database Browser</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Database browser
        <div class="small">Quick search across core tables</div>
      </div>
    </div>

    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('queue') }}">Menu queue</a>
      <a class="pill" href="{{ url_for('start') }}">Go to first new</a>
    </div>
  </div>

  <div style="padding:14px; overflow:auto;">
    <div class="card">
      <div class="cardHeader">
        <form method="get" action="{{ url_for('browse') }}" class="btnrow" style="width:100%;">
          <div style="min-width: 160px;">
            <label for="table">Table</label>
            <select id="table" name="table">
              {% for t in tables %}
                <option value="{{ t.key }}" {% if t.key == table_key %}selected{% endif %}>{{ t.label }}</option>
              {% endfor %}
            </select>
          </div>
          <div style="min-width: 200px; flex:1;">
            <label for="q">Search</label>
            <input id="q" name="q" placeholder="Search text" value="{{ q }}">
          </div>
          <div style="min-width: 120px;">
            <label for="limit">Limit</label>
            <input id="limit" name="limit" inputmode="numeric" value="{{ limit }}">
          </div>
          <div style="align-self:flex-end;">
            <button class="primary" type="submit">Apply</button>
          </div>
        </form>
      </div>
      <div class="cardBody">
        <div class="small">Showing {{ row_count }} row(s) from <b>{{ table_label }}</b>.</div>
        <div class="btnrow" style="margin-top:10px;">
          <form method="get" action="{{ url_for('strain_lookup') }}" class="btnrow">
            <input name="q" placeholder="Find shops carrying strain (e.g. amnesia haze)" value="{{ q if table_key=='strains' else '' }}" style="min-width:320px;">
            <button class="ghost" type="submit">Find shops by strain</button>
          </form>
        </div>
      </div>
      <div class="tableWrap browse">
        <table>
          <thead>
            <tr>
              {% for col in columns %}
                <th>{{ col }}</th>
              {% endfor %}
              {% if table_key == 'shops' %}
                <th>action</th>
              {% endif %}
            </tr>
          </thead>
          <tbody>
            {% for r in rows %}
              <tr>
                {% for col in columns %}
                  <td>{{ r[col] }}</td>
                {% endfor %}
                {% if table_key == 'shops' %}
                  <td><a class="pill" href="{{ url_for('digitised_shop_menu', shop_id=r['id']) }}">Digitised menu</a></td>
                {% endif %}
              </tr>
            {% endfor %}
            {% if not rows %}
              <tr><td colspan="{{ columns|length + (1 if table_key=='shops' else 0) }}" class="small">No results.</td></tr>
            {% endif %}
          </tbody>
        </table>
      </div>
    </div>
  </div>
</body>
</html>
"""

STRAIN_LOOKUP_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Shops By Strain</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Shops carrying strain
        <div class="small">Search active offerings across shops</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('browse') }}">Browse DB</a>
      <a class="pill" href="{{ url_for('queue') }}">Menu queue</a>
      <a class="pill" href="{{ url_for('strain_consolidate') }}">Consolidate strains</a>
    </div>
  </div>

  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width: 1100px; margin: 0 auto;">
      <div class="cardHeader">
        <form method="get" action="{{ url_for('strain_lookup') }}" class="btnrow" style="width:100%;">
          <div style="min-width:280px; flex:1;">
            <label for="q">Strain search</label>
            <input id="q" name="q" value="{{ q }}" placeholder="e.g. amnesia haze" autofocus>
          </div>
          <div style="min-width:120px;">
            <label for="limit">Limit</label>
            <input id="limit" name="limit" value="{{ limit }}" inputmode="numeric">
          </div>
          <div style="align-self:flex-end;">
            <button class="primary" type="submit">Search</button>
          </div>
        </form>
      </div>
      <div class="cardBody">
        <div class="small">
          {% if q %}
            {{ row_count }} result(s), {{ unique_shops }} unique shop(s).
          {% else %}
            Enter a strain name to search active offerings.
          {% endif %}
        </div>
      </div>

      <div class="tableWrap browse">
        <table>
          <thead>
            <tr>
              <th>strain</th>
              <th>shop</th>
              <th>city</th>
              <th>grower</th>
              <th>price</th>
              <th>type</th>
              <th>last seen</th>
              <th>actions</th>
            </tr>
          </thead>
          <tbody>
            {% for r in rows %}
              <tr>
                <td>{{ r['strain'] }}</td>
                <td>{{ r['shop'] }}</td>
                <td>{{ r['city'] }}</td>
                <td>{{ r['grower'] or '—' }}</td>
                <td>{{ r['price_currency'] }}{{ '%.2f'|format(r['price_amount']) }}/{{ r['price_unit'] }}</td>
                <td>{{ r['base_type'] }}{% if r['is_cali'] %} (cali){% endif %}</td>
                <td>{{ r['last_seen_at_utc'] }}</td>
                <td>
                  <a class="pill" href="{{ url_for('digitised_shop_menu', shop_id=r['shop_id']) }}">Digitised menu</a>
                  <a class="pill" href="{{ url_for('shop_view', shop_id=r['shop_id']) }}">Open shop</a>
                </td>
              </tr>
            {% endfor %}
            {% if not rows and q %}
              <tr><td colspan="8" class="small">No active offerings found.</td></tr>
            {% endif %}
          </tbody>
        </table>
      </div>
    </div>
  </div>
</body>
</html>
"""

STRAIN_CONSOLIDATE_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Consolidate Strains</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Consolidate strains
        <div class="small">Merge typos and variants into a canonical strain name</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('browse') }}">Browse DB</a>
      <a class="pill" href="{{ url_for('strain_lookup') }}">Shops by strain</a>
    </div>
  </div>

  {% if message %}
    <div id="toast" class="toast {{ message_kind }}">{{ message }}</div>
  {% endif %}

  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width: 1200px; margin: 0 auto;">
      <div class="cardHeader">
        <form method="get" action="{{ url_for('strain_consolidate') }}" class="btnrow" style="width:100%;">
          <div style="min-width:280px; flex:1;">
            <label for="q">Find variants</label>
            <input id="q" name="q" value="{{ q }}" placeholder="e.g. amnesia, haze, runtz" autofocus>
          </div>
          <div style="min-width:120px;">
            <label for="limit">Limit</label>
            <input id="limit" name="limit" value="{{ limit }}" inputmode="numeric">
          </div>
          <div style="align-self:flex-end;">
            <button class="primary" type="submit">Search</button>
          </div>
        </form>
      </div>

      <div class="cardBody">
        <div class="small">
          {% if q %}
            Showing {{ rows|length }} of {{ total_matches }} matching strain(s).
          {% else %}
            Showing {{ rows|length }} of {{ total_matches }} total strain(s).
          {% endif %}
          Select variant rows, set the canonical name, then merge.
        </div>
      </div>

      <form method="post" action="{{ url_for('strain_consolidate_post') }}">
        <input type="hidden" name="q" value="{{ q }}">
        <input type="hidden" name="limit" value="{{ limit }}">

        <div class="cardBody" style="border-top:1px solid var(--border);">
          <div class="btnrow">
            <div style="min-width:280px; flex:1;">
              <label for="canonical_name">Canonical name</label>
              <input id="canonical_name" name="canonical_name" value="{{ canonical_seed }}" placeholder="e.g. Amnesia Haze" required>
            </div>
            <div style="align-self:flex-end;" class="btnrow">
              <button id="select-all-strains" type="button" class="ghost">Select all shown</button>
              <button id="clear-all-strains" type="button" class="ghost">Clear selection</button>
              <button class="primary" type="submit">Merge selected strains</button>
            </div>
          </div>
        </div>

        <div class="tableWrap browse">
          <table>
            <thead>
              <tr>
                <th style="width:46px;">pick</th>
                <th>id</th>
                <th>display</th>
                <th>normalised</th>
                <th>menu refs</th>
                <th>active refs</th>
                <th>offering refs</th>
                <th>created</th>
                <th>quick action</th>
              </tr>
            </thead>
            <tbody>
              {% for r in rows %}
                <tr>
                  <td><input type="checkbox" name="strain_ids" value="{{ r['id'] }}"></td>
                  <td>{{ r['id'] }}</td>
                  <td>{{ r['name_display'] }}</td>
                  <td>{{ r['name_normalised'] }}</td>
                  <td>{{ r['menu_refs'] }}</td>
                  <td>{{ r['active_refs'] }}</td>
                  <td>{{ r['offering_refs'] }}</td>
                  <td>{{ r['created_at'] }}</td>
                  <td>
                    <button type="button" class="ghost fill-canonical-btn" data-name="{{ r['name_display'] }}">Use as canonical</button>
                  </td>
                </tr>
              {% endfor %}
              {% if not rows %}
                <tr><td colspan="9" class="small">No strains found for this search.</td></tr>
              {% endif %}
            </tbody>
          </table>
        </div>
      </form>
    </div>
  </div>

  <script>
    const toast = document.getElementById('toast');
    if (toast) setTimeout(() => { toast.style.display = 'none'; }, 4500);

    const checkboxes = () => Array.from(document.querySelectorAll('input[name="strain_ids"]'));
    const selectAllBtn = document.getElementById('select-all-strains');
    const clearAllBtn = document.getElementById('clear-all-strains');
    const canonicalInput = document.getElementById('canonical_name');

    if (selectAllBtn) {
      selectAllBtn.addEventListener('click', () => {
        checkboxes().forEach(cb => { cb.checked = true; });
      });
    }
    if (clearAllBtn) {
      clearAllBtn.addEventListener('click', () => {
        checkboxes().forEach(cb => { cb.checked = false; });
      });
    }

    document.querySelectorAll('.fill-canonical-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        if (!canonicalInput) return;
        canonicalInput.value = btn.getAttribute('data-name') || '';
        canonicalInput.focus();
      });
    });
  </script>
</body>
</html>
"""

SHOP_DIGITISED_TMPL = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Digitised Shop Menu</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>{{ css }}</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <div class="logo"></div>
      <div>
        Digitised menu
        <div class="small">{{ city }} - {{ shop_name }}</div>
      </div>
    </div>
    <div class="btnrow">
      <a class="pill" href="{{ url_for('main_menu') }}">Main menu</a>
      <a class="pill" href="{{ url_for('browse') }}">Browse DB</a>
      <a class="pill" href="{{ url_for('shop_view', shop_id=shop_id) }}">Open data entry</a>
      <a class="pill" href="{{ url_for('strain_consolidate') }}">Consolidate strains</a>
    </div>
  </div>

  <div style="padding:14px; overflow:auto;">
    <div class="card" style="max-width: 1200px; margin: 0 auto;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Current menu entries</div>
          <div class="small">These are the currently digitised entries in `menu_entries`.</div>
        </div>
      </div>
      <div class="tableWrap browse">
        <table>
          <thead>
            <tr><th>strain</th><th>grower</th><th>type</th><th>price</th><th>notes</th></tr>
          </thead>
          <tbody>
            {% for r in menu_rows %}
              <tr>
                <td>{{ r['strain'] }}</td>
                <td>{{ r['grower'] or '—' }}</td>
                <td>{{ r['base_type'] }}{% if r['is_cali'] %} (cali){% endif %}</td>
                <td>
                  {% if r['package_weight_g'] and r['package_weight_g'] != 1 %}
                    {{ r['price_currency'] }}{{ '%.2f'|format(r['package_price_amount']) }}/{{ r['package_weight_g'] }}g pack ·
                  {% endif %}
                  {{ r['price_currency'] }}{{ '%.2f'|format(r['price_amount']) }}/{{ r['price_unit'] }}
                </td>
                <td>{{ r['notes'] }}</td>
              </tr>
            {% endfor %}
            {% if not menu_rows %}
              <tr><td colspan="5" class="small">No digitised menu entries yet for this shop.</td></tr>
            {% endif %}
          </tbody>
        </table>
      </div>
    </div>

    <div class="card" style="max-width: 1200px; margin: 14px auto 0;">
      <div class="cardHeader">
        <div>
          <div style="font-weight:800;">Offerings catalogue</div>
          <div class="small">Long-term offering state from `shop_offerings`.</div>
        </div>
      </div>
      <div class="tableWrap browse">
        <table>
          <thead>
            <tr><th>strain</th><th>grower</th><th>status</th><th>type</th><th>price</th><th>last seen</th><th>notes</th></tr>
          </thead>
          <tbody>
            {% for r in offering_rows %}
              <tr>
                <td>{{ r['strain'] }}</td>
                <td>{{ r['grower'] or '—' }}</td>
                <td>{{ r['status'] }}</td>
                <td>{{ r['base_type'] }}{% if r['is_cali'] %} (cali){% endif %}</td>
                <td>
                  {% if r['package_weight_g'] and r['package_weight_g'] != 1 %}
                    {{ r['price_currency'] }}{{ '%.2f'|format(r['package_price_amount']) }}/{{ r['package_weight_g'] }}g pack ·
                  {% endif %}
                  {{ r['price_currency'] }}{{ '%.2f'|format(r['price_amount']) }}/{{ r['price_unit'] }}
                </td>
                <td>{{ r['last_seen_at_utc'] }}</td>
                <td>{{ r['notes'] }}</td>
              </tr>
            {% endfor %}
            {% if not offering_rows %}
              <tr><td colspan="7" class="small">No offerings recorded yet.</td></tr>
            {% endif %}
          </tbody>
        </table>
      </div>
    </div>
  </div>
</body>
</html>
"""


# -----------------------------------------------------------------------------
# Flask app
# -----------------------------------------------------------------------------

def create_app(
    db_path: str,
    shops_csv: str,
    menus_dir: str,
    scraper_path: Optional[str] = None,
    json_export_dir: Optional[str] = None,
    watch_dir: Optional[str] = None,
) -> Flask:
    """Create the Flask app."""
    app = Flask(__name__)
    app.jinja_env.filters["nice_date"] = nice_date
    app.jinja_env.filters["menu_age"] = menu_age
    app.config["DB_PATH"] = db_path
    app.config["SHOPS_CSV"] = shops_csv
    app.config["MENUS_DIR"] = menus_dir
    app.config["BASE_DIR"] = os.path.dirname(os.path.abspath(__file__))
    app.config["SCRAPER_PATH"] = scraper_path or os.path.join(app.config["BASE_DIR"], DEFAULT_SCRAPER_SCRIPT)
    app.config["JSON_EXPORT_DIR"] = json_export_dir or app.config["BASE_DIR"]
    app.config["WATCH_DIR"] = os.path.abspath(watch_dir or DEFAULT_BFWATCH_DIR)

    def conn() -> sqlite3.Connection:
        """Get a connection and ensure schema exists."""
        c = db_connect(app.config["DB_PATH"])
        db_init(c)
        return c

    # Links that change data despite being plain links (finishing a menu can discontinue offerings).
    CHANGING_LINKS = {"finish_menu"}

    @app.before_request
    def refuse_requests_from_other_sites() -> Optional[Response]:
        """Only the admin's own pages may change data.

        Any website open in the same browser could otherwise submit a form or load an
        image pointing at 127.0.0.1:5000 and delete, merge or finish things unseen.
        Browsers say where a request came from (Origin, Sec-Fetch-Site); tools such as
        curl send neither and are allowed, as they are not a browser-borne risk.
        """
        changing = request.method not in ("GET", "HEAD", "OPTIONS") or request.endpoint in CHANGING_LINKS
        if not changing:
            return None
        own_origin = f"{request.scheme}://{request.host}"
        origin = request.headers.get("Origin")
        fetch_site = request.headers.get("Sec-Fetch-Site")
        if origin is not None and origin.rstrip("/") != own_origin:
            allowed = False
        elif fetch_site is not None:
            allowed = fetch_site in ("same-origin", "none")
        else:
            allowed = True
        if allowed:
            return None
        return Response("Refused: this action can only be started from the admin's own pages.",
                        status=403, mimetype="text/plain")

    # -------------------------------------------------------------------------
    # Query helpers
    # -------------------------------------------------------------------------

    def get_menu_counts(c: sqlite3.Connection, only_visible: bool = False) -> Dict[str, int]:
        """Counts of menus by status."""
        if only_visible:
            return {
                "new": int(
                    c.execute(
                        """
                        SELECT COUNT(*) AS n
                        FROM menus m
                        JOIN shops s ON s.id = m.shop_id
                        WHERE m.status = 'new'
                          AND COALESCE(s.show_in_admin, 1) = 1
                          AND COALESCE(s.is_closed, 0) = 0;
                        """
                    ).fetchone()["n"]
                ),
                "error": int(
                    c.execute(
                        """
                        SELECT COUNT(*) AS n
                        FROM menus m
                        JOIN shops s ON s.id = m.shop_id
                        WHERE m.status = 'error'
                          AND COALESCE(s.show_in_admin, 1) = 1
                          AND COALESCE(s.is_closed, 0) = 0;
                        """
                    ).fetchone()["n"]
                ),
                "processed": int(
                    c.execute(
                        """
                        SELECT COUNT(*) AS n
                        FROM menus m
                        JOIN shops s ON s.id = m.shop_id
                        WHERE m.status = 'processed'
                          AND COALESCE(s.show_in_admin, 1) = 1
                          AND COALESCE(s.is_closed, 0) = 0;
                        """
                    ).fetchone()["n"]
                ),
            }
        return {
            "new": int(c.execute("SELECT COUNT(*) AS n FROM menus WHERE status='new';").fetchone()["n"]),
            "error": int(c.execute("SELECT COUNT(*) AS n FROM menus WHERE status='error';").fetchone()["n"]),
            "processed": int(c.execute("SELECT COUNT(*) AS n FROM menus WHERE status='processed';").fetchone()["n"]),
        }

    def get_db_counts(c: sqlite3.Connection) -> Dict[str, int]:
        """Counts of core tables."""
        return {
            "shops": int(c.execute("SELECT COUNT(*) AS n FROM shops;").fetchone()["n"]),
            "menus": int(c.execute("SELECT COUNT(*) AS n FROM menus;").fetchone()["n"]),
            "menu_images": int(c.execute("SELECT COUNT(*) AS n FROM menu_images;").fetchone()["n"]),
            "growers": int(c.execute("SELECT COUNT(*) AS n FROM growers;").fetchone()["n"]),
            "site_updates": int(c.execute("SELECT COUNT(*) AS n FROM site_updates WHERE is_published = 1;").fetchone()["n"]),
            "strains": int(c.execute("SELECT COUNT(*) AS n FROM strains;").fetchone()["n"]),
            "menu_entries": int(c.execute("SELECT COUNT(*) AS n FROM menu_entries;").fetchone()["n"]),
            "shop_offerings": int(c.execute("SELECT COUNT(*) AS n FROM shop_offerings;").fetchone()["n"]),
            "menu_history": int(c.execute("SELECT COUNT(*) AS n FROM menu_history;").fetchone()["n"]),
            "offering_history": int(c.execute("SELECT COUNT(*) AS n FROM offering_history;").fetchone()["n"]),
        }

    def get_shop_choices(c: sqlite3.Connection) -> List[sqlite3.Row]:
        """All shops that have a menu record, showing the current menu status."""
        return c.execute(
            """
            SELECT s.id AS shop_id, s.name, s.city, m.status
            FROM shops s
            JOIN menus m ON m.shop_id = s.id
            WHERE COALESCE(s.show_in_admin, 1) = 1
              AND COALESCE(s.is_closed, 0) = 0
            ORDER BY s.city, s.name;
            """
        ).fetchall()

    def get_grower_cali(c: sqlite3.Connection) -> Dict[str, bool]:
        """Whether each grower's listings are mostly Cali, so the entry form can tick it for them."""
        return {
            r["grower"]: int(r["cali"] or 0) * 2 > int(r["n"])
            for r in c.execute(
                """
                SELECT TRIM(grower) AS grower, COUNT(*) AS n, SUM(is_cali) AS cali
                FROM shop_offerings
                WHERE TRIM(grower) <> ''
                GROUP BY TRIM(grower) COLLATE NOCASE;
                """
            )
        }

    def get_known_growers(c: sqlite3.Connection) -> List[str]:
        """Return the user-managed grower catalogue used by entry dropdowns."""
        rows = c.execute(
            "SELECT name FROM growers ORDER BY name COLLATE NOCASE;"
        ).fetchall()
        return [str(r["name"]) for r in rows]

    def get_queue_ids(c: sqlite3.Connection) -> List[int]:
        """Shop IDs that are currently 'new' (the processing queue)."""
        rows = c.execute(
            """
            SELECT s.id
            FROM shops s
            JOIN menus m ON m.shop_id = s.id
            WHERE m.status = 'new'
              AND COALESCE(s.show_in_admin, 1) = 1
              AND COALESCE(s.is_closed, 0) = 0
            ORDER BY s.city, s.name;
            """
        ).fetchall()
        return [int(r["id"]) for r in rows]

    def get_prev_next_new(c: sqlite3.Connection, shop_id: int) -> Tuple[Optional[int], Optional[int]]:
        """Return (prev_id, next_id) within the 'new' queue."""
        ids = get_queue_ids(c)
        if not ids:
            return None, None
        if shop_id not in ids:
            return None, ids[0]
        i = ids.index(shop_id)
        prev_id = ids[i - 1] if i > 0 else None
        next_id = ids[i + 1] if i < len(ids) - 1 else None
        return prev_id, next_id

    def get_menu_entry_row(c: sqlite3.Connection, shop_id: int, entry_id: int) -> Optional[sqlite3.Row]:
        """Fetch a single menu entry for edit by entry_id."""
        return c.execute(
            """
            SELECT me.id AS entry_id,
                   me.shop_id, me.strain_id,
                   st.name_display AS strain_name,
                   me.base_type, me.is_cali, me.is_legal,
                   me.grower,
                   me.price_currency, me.price_amount, me.price_unit,
                   me.package_price_amount, me.package_weight_g,
                   me.notes
            FROM menu_entries me
            JOIN strains st ON st.id = me.strain_id
            WHERE me.shop_id = ? AND me.id = ?;
            """,
            (shop_id, entry_id),
        ).fetchone()

    def get_shop_page_context(c: sqlite3.Connection, shop_id: int) -> Dict:
        """Build the full page context dict for the main shop view."""
        row = c.execute(
            """
            SELECT s.id AS shop_id, s.name, s.city,
                   m.local_path, m.image_url, m.status, m.sha256
            FROM shops s
            JOIN menus m ON m.shop_id = s.id
            WHERE s.id = ?;
            """,
            (shop_id,),
        ).fetchone()
        if not row:
            return {}

        menu_entries = c.execute(
            """
            SELECT me.id AS entry_id,
                   me.strain_id,
                   st.name_display AS strain_name,
                   me.base_type, me.is_cali, me.is_legal,
                   me.grower,
                   me.price_currency, me.price_amount, me.price_unit,
                   me.package_price_amount, me.package_weight_g,
                   me.notes
            FROM menu_entries me
            JOIN strains st ON st.id = me.strain_id
            WHERE me.shop_id = ?
            ORDER BY st.name_display;
            """,
            (shop_id,),
        ).fetchall()

        offerings = c.execute(
            """
            SELECT so.id AS offering_id, so.strain_id,
                   st.name_display AS strain_name,
                   so.status, so.last_seen_at_utc, so.manual_status_lock,
                   so.discontinued_until_utc, so.package_weight_g, so.is_legal
            FROM shop_offerings so
            JOIN strains st ON st.id = so.strain_id
            WHERE so.shop_id = ?
            ORDER BY
                CASE so.status WHEN 'active' THEN 0 ELSE 1 END,
                st.name_display;
            """,
            (shop_id,),
        ).fetchall()

        menu_entry_count = len(menu_entries)
        active_unlocked_count = count_active_unlocked_offerings_for_shop(c, shop_id)
        would_auto_discontinue = count_would_auto_discontinue_for_shop(c, shop_id)
        finish_requires_mass_confirm = (
            menu_entry_count > 0
            and active_unlocked_count >= 5
            and would_auto_discontinue == active_unlocked_count
        )

        counts = get_menu_counts(c, only_visible=True)

        image_rows = c.execute(
            """
            SELECT mi.position, mi.image_url, mi.local_path
            FROM menu_images mi
            JOIN menus m ON m.id = mi.menu_id
            WHERE m.shop_id = ?
            ORDER BY mi.position;
            """,
            (shop_id,),
        ).fetchall()
        if image_rows:
            menu_images = [
                {
                    "position": int(image["position"]),
                    "image_url": str(image["image_url"] or ""),
                    "local_path": str(image["local_path"] or ""),
                    "file_exists": bool(image["local_path"] and os.path.exists(str(image["local_path"]))),
                }
                for image in image_rows
            ]
        else:
            local_path = str(row["local_path"] or "")
            menu_images = [
                {
                    "position": 0,
                    "image_url": str(row["image_url"] or ""),
                    "local_path": local_path,
                    "file_exists": bool(local_path and os.path.exists(local_path)),
                }
            ]

        return {
            "shop_id": int(row["shop_id"]),
            "shop_name": row["name"],
            "city": row["city"],
            "menu_images": menu_images,
            "menu_image_count": len(menu_images),
            "menu_status": row["status"],
            "menu_revision": row['sha256'] or '',
            "menu_entries": menu_entries,
            "offerings": offerings,
            "menu_entry_count": menu_entry_count,
            "active_unlocked_count": active_unlocked_count,
            "would_auto_discontinue": would_auto_discontinue,
            "finish_requires_mass_confirm": finish_requires_mass_confirm,
            "new_count": counts["new"],
            "shop_choices": get_shop_choices(c),
            "current_shop_id": int(row["shop_id"]),
            "unit": DEFAULT_UNIT,
            "known_growers": get_known_growers(c),
            "grower_cali": get_grower_cali(c),
            "known_package_weights": KNOWN_PACKAGE_WEIGHTS,
        }

    def list_strains_for_consolidation(
        c: sqlite3.Connection,
        q: str,
        limit: int,
    ) -> Tuple[List[sqlite3.Row], int]:
        """Return strain rows + total matches for consolidation UI."""
        q = (q or "").strip().lower()
        params: List[object] = []
        where = ""
        if q:
            where = "WHERE LOWER(st.name_display) LIKE ? OR st.name_normalised LIKE ?"
            like = f"%{q}%"
            params.extend([like, like])

        count_sql = f"SELECT COUNT(*) AS n FROM strains st {where};"
        total_row = c.execute(count_sql, params).fetchone()
        total_matches = int(total_row["n"] if total_row else 0)

        rows = c.execute(
            f"""
            SELECT st.id,
                   st.name_display,
                   st.name_normalised,
                   st.created_at,
                   COALESCE(me.menu_refs, 0) AS menu_refs,
                   COALESCE(so.active_refs, 0) AS active_refs,
                   COALESCE(so.total_refs, 0) AS offering_refs
            FROM strains st
            LEFT JOIN (
                SELECT strain_id, COUNT(*) AS menu_refs
                FROM menu_entries
                GROUP BY strain_id
            ) me ON me.strain_id = st.id
            LEFT JOIN (
                SELECT strain_id,
                       SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_refs,
                       COUNT(*) AS total_refs
                FROM shop_offerings
                GROUP BY strain_id
            ) so ON so.strain_id = st.id
            {where}
            ORDER BY st.name_display
            LIMIT ?;
            """,
            [*params, limit],
        ).fetchall()

        return rows, total_matches

    browse_specs = {
        "shops": {
            "label": "Shops",
            "sql": (
                "SELECT s.id, s.name, s.city, s.shop_url, s.show_in_admin, s.is_closed, s.created_at, s.updated_at "
                "FROM shops s"
            ),
            "columns": ["id", "name", "city", "shop_url", "show_in_admin", "is_closed", "created_at", "updated_at"],
            "search_cols": ["s.name", "s.city", "s.shop_url", "CAST(s.id AS TEXT)"],
            "where": ["COALESCE(s.show_in_admin, 1) = 1", "COALESCE(s.is_closed, 0) = 0"],
            "order_by": "s.city, s.name",
        },
        "menus": {
            "label": "Menus",
            "sql": (
                "SELECT m.id AS menu_id, s.city AS city, s.name AS shop, "
                "m.status, m.fetched_at_utc, "
                "MAX(1, (SELECT COUNT(*) FROM menu_images mi WHERE mi.menu_id = m.id)) AS image_count, "
                "m.image_url, m.local_path, m.sha256, m.bytes "
                "FROM menus m JOIN shops s ON s.id = m.shop_id"
            ),
            "columns": [
                "menu_id",
                "city",
                "shop",
                "status",
                "fetched_at_utc",
                "image_count",
                "image_url",
                "local_path",
                "sha256",
                "bytes",
            ],
            "search_cols": [
                "s.name",
                "s.city",
                "m.status",
                "m.image_url",
                "m.local_path",
                "m.sha256",
                "CAST(m.id AS TEXT)",
            ],
            "where": ["COALESCE(s.show_in_admin, 1) = 1", "COALESCE(s.is_closed, 0) = 0"],
            "order_by": "m.fetched_at_utc DESC",
        },
        "menu_history": {
            "label": "Menu history",
            "sql": (
                "SELECT mh.id AS history_id, s.city AS city, s.name AS shop, "
                "mh.event_type, mh.status, mh.fetched_at_utc, mh.image_url, "
                "mh.local_path, mh.sha256, mh.bytes "
                "FROM menu_history mh JOIN shops s ON s.id = mh.shop_id"
            ),
            "columns": [
                "history_id",
                "city",
                "shop",
                "event_type",
                "status",
                "fetched_at_utc",
                "image_url",
                "local_path",
                "sha256",
                "bytes",
            ],
            "search_cols": [
                "s.name",
                "s.city",
                "mh.event_type",
                "mh.status",
                "mh.image_url",
                "mh.local_path",
                "mh.sha256",
                "CAST(mh.id AS TEXT)",
            ],
            "where": ["COALESCE(s.show_in_admin, 1) = 1", "COALESCE(s.is_closed, 0) = 0"],
            "order_by": "mh.fetched_at_utc DESC, mh.id DESC",
        },
        "strains": {
            "label": "Strains",
            "sql": (
                "SELECT DISTINCT st.id, st.name_display, st.name_normalised, st.created_at "
                "FROM strains st "
                "JOIN shop_offerings so ON so.strain_id = st.id "
                "JOIN shops s ON s.id = so.shop_id"
            ),
            "columns": ["id", "name_display", "name_normalised", "created_at"],
            "search_cols": ["st.name_display", "st.name_normalised", "CAST(st.id AS TEXT)"],
            "where": [
                "so.status = 'active'",
                "COALESCE(s.show_in_admin, 1) = 1",
                "COALESCE(s.is_closed, 0) = 0",
            ],
            "order_by": "st.name_display",
        },
        "menu_entries": {
            "label": "Menu entries",
            "sql": (
                "SELECT me.id AS entry_id, s.city AS city, s.name AS shop, "
                "st.name_display AS strain, me.base_type, me.is_cali, "
                "me.grower, me.price_currency, me.price_amount, me.price_unit, "
                "me.package_price_amount, me.package_weight_g, me.notes, me.created_at "
                "FROM menu_entries me "
                "JOIN shops s ON s.id = me.shop_id "
                "JOIN strains st ON st.id = me.strain_id"
            ),
            "columns": [
                "entry_id",
                "city",
                "shop",
                "strain",
                "base_type",
                "is_cali",
                "grower",
                "price_currency",
                "price_amount",
                "price_unit",
                "package_price_amount",
                "package_weight_g",
                "notes",
                "created_at",
            ],
            "search_cols": [
                "s.name",
                "s.city",
                "st.name_display",
                "me.base_type",
                "me.grower",
                "me.notes",
                "CAST(me.id AS TEXT)",
            ],
            "where": ["COALESCE(s.show_in_admin, 1) = 1", "COALESCE(s.is_closed, 0) = 0"],
            "order_by": "me.created_at DESC",
        },
        "shop_offerings": {
            "label": "Offerings",
            "sql": (
                "SELECT so.id AS offering_id, s.city AS city, s.name AS shop, "
                "st.name_display AS strain, so.status, so.last_seen_at_utc, "
                "so.manual_status_lock, so.discontinued_until_utc, "
                "so.base_type, so.is_cali, so.grower, so.price_currency, so.price_amount, "
                "so.price_unit, so.package_price_amount, so.package_weight_g, so.notes, so.updated_at "
                "FROM shop_offerings so "
                "JOIN shops s ON s.id = so.shop_id "
                "JOIN strains st ON st.id = so.strain_id"
            ),
            "columns": [
                "offering_id",
                "city",
                "shop",
                "strain",
                "status",
                "last_seen_at_utc",
                "manual_status_lock",
                "discontinued_until_utc",
                "base_type",
                "is_cali",
                "grower",
                "price_currency",
                "price_amount",
                "price_unit",
                "package_price_amount",
                "package_weight_g",
                "notes",
                "updated_at",
            ],
            "search_cols": [
                "s.name",
                "s.city",
                "st.name_display",
                "so.status",
                "so.grower",
                "so.notes",
                "CAST(so.id AS TEXT)",
            ],
            "where": [
                "so.status = 'active'",
                "COALESCE(s.show_in_admin, 1) = 1",
                "COALESCE(s.is_closed, 0) = 0",
            ],
            "order_by": "so.updated_at DESC",
        },
        "offering_history": {
            "label": "Offering history",
            "sql": (
                "SELECT oh.id AS history_id, s.city AS city, s.name AS shop, "
                "st.name_display AS strain, oh.event_type, oh.status, "
                "oh.observed_at_utc, oh.base_type, oh.is_cali, "
                "oh.grower, oh.price_currency, oh.price_amount, oh.price_unit, "
                "oh.package_price_amount, oh.package_weight_g, oh.notes, oh.source "
                "FROM offering_history oh "
                "JOIN shops s ON s.id = oh.shop_id "
                "JOIN strains st ON st.id = oh.strain_id"
            ),
            "columns": [
                "history_id",
                "city",
                "shop",
                "strain",
                "event_type",
                "status",
                "observed_at_utc",
                "base_type",
                "is_cali",
                "grower",
                "price_currency",
                "price_amount",
                "price_unit",
                "package_price_amount",
                "package_weight_g",
                "notes",
                "source",
            ],
            "search_cols": [
                "s.name",
                "s.city",
                "st.name_display",
                "oh.event_type",
                "oh.status",
                "oh.grower",
                "oh.notes",
                "oh.source",
                "CAST(oh.id AS TEXT)",
            ],
            "where": ["COALESCE(s.show_in_admin, 1) = 1", "COALESCE(s.is_closed, 0) = 0"],
            "order_by": "oh.observed_at_utc DESC, oh.id DESC",
        },
    }

    # -------------------------------------------------------------------------
    # Routes
    # -------------------------------------------------------------------------

    @app.get("/")
    def main_menu() -> Response:
        """Main menu landing page."""
        message = request.args.get("msg", "")
        c = conn()
        menu_counts = get_menu_counts(c, only_visible=True)
        db_counts = get_db_counts(c)
        old_menu_count = sum(1 for row in queue_rows(c) if row["old"])
        c.close()

        try:
            _fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
            _master_fields, master_rows = read_master_location_catalog(app.config["BASE_DIR"])
            coverage = build_shop_coverage(catalog_rows, master_rows)
        except (OSError, ValueError, KeyError):
            coverage = {"active_missing_from_map": [], "open_map_not_active": []}

        shops_csv = app.config["SHOPS_CSV"]
        menus_dir = app.config["MENUS_DIR"]
        scraper_path = app.config["SCRAPER_PATH"]
        watch_dir = app.config["WATCH_DIR"]
        watch_ready = all(
            os.path.exists(os.path.join(watch_dir, filename))
            for filename in ("generate_watch_data.py", "upload_watch_map.py")
        )

        price_check_count = 0
        try:
            with open(os.path.join(app.config["JSON_EXPORT_DIR"], "manifest.json"), encoding="utf-8") as handle:
                price_check_count = int(json.load(handle).get("counts", {}).get("price_checks", 0) or 0)
        except (OSError, ValueError, TypeError):
            pass

        todo = [
            {"label": "New menus to enter", "count": menu_counts["new"],
             "href": url_for("start"), "action": "Start data entry"},
            {"label": "Scraper errors", "count": menu_counts["error"], "hint": "Menus that couldn't be downloaded.",
             "href": url_for("queue"), "action": "Open queue"},
            {"label": "Prices to check", "count": price_check_count,
             "hint": "Probable typos; the site leaves them out of comparisons.",
             "href": url_for("price_checks_page"), "action": "Price checks"},
            {"label": "Menus over a year old", "count": old_menu_count,
             "hint": "Shown on the site but left out of comparisons. The queue lists them oldest first.",
             "href": url_for("queue"), "action": "Oldest first"},
            {"label": "Shops missing from the map", "count": len(coverage["active_missing_from_map"]),
             "href": url_for("shop_coverage"), "action": "Shop coverage"},
            {"label": "Map shops without a menu", "count": len(coverage["open_map_not_active"]), "info": True,
             "hint": "On the map, but with no menu page to track. Fine if they don't publish one.",
             "href": url_for("shop_coverage"), "action": "Shop coverage"},
            {"label": "Website changes not yet published", "pending": True, "id": "todo-publish",
             "href": url_for("publish_page"), "action": "Publish"},
        ]

        return Response(
            render_template_string(
                MAIN_TMPL,
                css=BASE_CSS,
                todo=todo,
                last_publish=last_publish_outcome(app.config["BASE_DIR"]),
                price_check_count=price_check_count,
                message=message,
                menu_counts=menu_counts,
                db_counts=db_counts,
                db_path=app.config["DB_PATH"],
                json_export_dir=app.config["JSON_EXPORT_DIR"],
                shops_csv=shops_csv,
                menus_dir=menus_dir,
                scraper_path=scraper_path,
                watch_dir=watch_dir,
                watch_ready=watch_ready,
                shops_csv_exists=os.path.exists(shops_csv),
                scraper_exists=os.path.exists(scraper_path),
            )
        )

    @app.get("/growers")
    def growers() -> Response:
        """Manage the grower catalogue used by data-entry dropdowns."""
        message = (request.args.get("msg") or "").strip()
        message_kind = (request.args.get("kind") or "good").strip().lower()
        if message_kind not in {"good", "bad", "warn"}:
            message_kind = "good"
        c = conn()
        rows = c.execute(
            """
            SELECT g.id,
                   g.name,
                   (
                     SELECT COUNT(*) FROM menu_entries me
                     WHERE LOWER(TRIM(me.grower)) = LOWER(g.name)
                   ) + (
                     SELECT COUNT(*) FROM shop_offerings so
                     WHERE LOWER(TRIM(so.grower)) = LOWER(g.name)
                   ) AS usage_count
            FROM growers g
            ORDER BY g.name COLLATE NOCASE;
            """
        ).fetchall()
        c.close()
        return Response(
            render_template_string(
                GROWERS_TMPL,
                css=BASE_CSS,
                growers=rows,
                message=message,
                message_kind=message_kind,
            )
        )

    @app.post("/growers/add")
    def add_grower() -> Response:
        """Add a grower to the managed entry list."""
        name = re.sub(r"\s+", " ", (request.form.get("grower_name") or "").strip())
        if not name:
            return redirect(url_for("growers", kind="bad", msg="Enter a grower name."))
        if len(name) > 120:
            return redirect(url_for("growers", kind="bad", msg="Grower names must be 120 characters or fewer."))
        c = conn()
        try:
            c.execute(
                "INSERT INTO growers(name, created_at) VALUES(?, ?);",
                (name, utc_now_iso()),
            )
            c.commit()
        except sqlite3.IntegrityError:
            c.close()
            return redirect(url_for("growers", kind="warn", msg=f"{name} is already in the grower list."))
        c.close()
        return redirect(url_for("growers", msg=f"Added grower: {name}."))

    @app.post("/growers/<int:grower_id>/delete")
    def delete_grower(grower_id: int) -> Response:
        """Remove a grower from future dropdowns without rewriting saved records."""
        c = conn()
        row = c.execute("SELECT name FROM growers WHERE id = ?;", (grower_id,)).fetchone()
        if not row:
            c.close()
            return redirect(url_for("growers", kind="bad", msg="Grower not found."))
        name = str(row["name"])
        c.execute("DELETE FROM growers WHERE id = ?;", (grower_id,))
        c.commit()
        c.close()
        return redirect(
            url_for(
                "growers",
                msg=f"Removed {name} from the dropdown. Existing records were left unchanged.",
            )
        )

    @app.get("/updates")
    def site_updates() -> Response:
        """Manage the editorial cards exported to the public homepage."""
        message = (request.args.get("msg") or "").strip()
        message_kind = (request.args.get("kind") or "good").strip().lower()
        if message_kind not in {"good", "bad", "warn"}:
            message_kind = "good"
        c = conn()
        rows = c.execute(
            """
            SELECT id, title, body, category, link_url, link_label,
                   published_at_utc, is_published
            FROM site_updates
            ORDER BY published_at_utc DESC, id DESC;
            """
        ).fetchall()
        c.close()
        return Response(render_template_string(
            UPDATES_TMPL,
            css=BASE_CSS,
            updates=rows,
            message=message,
            message_kind=message_kind,
        ))

    @app.post("/updates/add")
    def add_site_update() -> Response:
        title = re.sub(r"\s+", " ", (request.form.get("title") or "").strip())
        body = re.sub(r"\s+", " ", (request.form.get("body") or "").strip())
        category = re.sub(r"\s+", " ", (request.form.get("category") or "News").strip())[:60]
        link_url = (request.form.get("link_url") or "").strip()
        link_label = re.sub(r"\s+", " ", (request.form.get("link_label") or "").strip())[:60]
        is_published = 1 if request.form.get("is_published") == "1" else 0
        if not title or not body:
            return redirect(url_for("site_updates", kind="bad", msg="Title and message are required."))
        if len(title) > 140 or len(body) > 1200:
            return redirect(url_for("site_updates", kind="bad", msg="That update is too long."))
        if link_url and not (link_url.startswith(("https://", "http://", "/")) or re.match(r"^[a-zA-Z0-9_.-]+\.html(?:[?#].*)?$", link_url)):
            return redirect(url_for("site_updates", kind="bad", msg="Use an http(s), root-relative, or local .html link."))
        now = utc_now_iso()
        c = conn()
        c.execute(
            """
            INSERT INTO site_updates(
                title, body, category, link_url, link_label,
                published_at_utc, is_published, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (title, body, category or "News", link_url, link_label, now, is_published, now, now),
        )
        c.commit()
        export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        c.close()
        return redirect(url_for("site_updates", msg=f"Saved homepage update: {title}"))

    def _price_option_from_form() -> Optional[Tuple[int, int, float, int]]:
        try:
            return (
                int(request.form.get("shop_id", "")),
                int(request.form.get("strain_id", "")),
                round(float(request.form.get("package_weight_g", "1")), 3),
                1 if str(request.form.get("is_legal", "0")) in {"1", "True", "true"} else 0,
            )
        except (TypeError, ValueError):
            return None

    @app.get("/price-checks")
    def price_checks_page() -> Response:
        """List prices flagged by the last export (see price_checks.py)."""
        message = request.args.get("msg", "")
        export_dir = app.config["JSON_EXPORT_DIR"]
        try:
            with open(os.path.join(export_dir, "active_offerings.json"), encoding="utf-8") as handle:
                offerings = json.load(handle)
        except (OSError, ValueError):
            offerings = []
        try:
            with open(os.path.join(export_dir, "manifest.json"), encoding="utf-8") as handle:
                exported = str(json.load(handle).get("exported_at_utc", ""))[:16].replace("T", " ")
        except (OSError, ValueError):
            exported = ""
        rows = price_checks.flagged_rows(offerings)
        for row in rows:
            row["reason_text"] = price_checks.describe(str(row.get("price_check") or "").split(","))
        c = conn()
        try:
            confirmations = c.execute(
                """
                SELECT pc.shop_id, pc.strain_id, pc.package_weight_g, pc.is_legal, pc.price_amount,
                       pc.confirmed_at_utc, s.name AS shop_name, s.city AS shop_city,
                       st.name_display AS strain_name
                FROM price_confirmations pc
                LEFT JOIN shops s ON s.id = pc.shop_id
                LEFT JOIN strains st ON st.id = pc.strain_id
                ORDER BY pc.confirmed_at_utc DESC;
                """
            ).fetchall()
        finally:
            c.close()
        return Response(
            render_template_string(
                PRICE_CHECKS_TMPL,
                css=BASE_CSS,
                message=message,
                rows=rows,
                confirmations=confirmations,
                exported=exported,
                rules=list(price_checks.REASONS.values()),
            )
        )

    @app.post("/price-checks/confirm")
    def confirm_price_check() -> Response:
        """Trust one pack option at its current price, then re-export."""
        option = _price_option_from_form()
        try:
            price = float(request.form.get("price_amount", ""))
        except (TypeError, ValueError):
            price = 0.0
        if not option or price <= 0:
            return redirect(url_for("price_checks_page", msg="That price could not be confirmed."))
        c = conn()
        try:
            c.execute(
                """
                INSERT OR REPLACE INTO price_confirmations(
                    shop_id, strain_id, package_weight_g, is_legal, price_amount, confirmed_at_utc
                ) VALUES(?, ?, ?, ?, ?, ?);
                """,
                (*option, price, utc_now_iso()),
            )
            c.commit()
            export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        finally:
            c.close()
        return redirect(url_for("price_checks_page", msg=f"Marked €{price:.2f}/g as correct. The site uses it again from this export."))

    @app.post("/price-checks/undo")
    def undo_price_check() -> Response:
        """Remove a confirmation so the price is checked again."""
        option = _price_option_from_form()
        if not option:
            return redirect(url_for("price_checks_page", msg="That confirmation could not be removed."))
        c = conn()
        try:
            c.execute(
                "DELETE FROM price_confirmations WHERE shop_id = ? AND strain_id = ? AND package_weight_g = ? AND is_legal = ?;",
                option,
            )
            c.commit()
            export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        finally:
            c.close()
        return redirect(url_for("price_checks_page", msg="Confirmation removed; the price is checked again."))

    @app.post("/updates/<int:update_id>/toggle")
    def toggle_site_update(update_id: int) -> Response:
        c = conn()
        c.execute(
            "UPDATE site_updates SET is_published = CASE is_published WHEN 1 THEN 0 ELSE 1 END, updated_at = ? WHERE id = ?;",
            (utc_now_iso(), update_id),
        )
        c.commit()
        export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        c.close()
        return redirect(url_for("site_updates", msg="Homepage update status changed."))

    @app.post("/updates/<int:update_id>/delete")
    def delete_site_update(update_id: int) -> Response:
        c = conn()
        c.execute("DELETE FROM site_updates WHERE id = ?;", (update_id,))
        c.commit()
        export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        c.close()
        return redirect(url_for("site_updates", msg="Homepage update deleted."))

    @app.get("/shops/nationwide")
    def nationwide_shops() -> Response:
        """Manage the master coffeeshop list used by the nationwide public map."""
        q = (request.args.get("q") or "").strip()
        message = (request.args.get("msg") or "").strip()
        message_kind = (request.args.get("kind") or "good").strip().lower()
        if message_kind not in {"good", "bad", "warn"}:
            message_kind = "good"

        _fieldnames, rows = read_master_location_catalog(app.config["BASE_DIR"])
        _catalog_fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        catalog_by_url = {
            normalise_url_path(row.get("shop_url")): row
            for row in catalog_rows
            if normalise_url_path(row.get("shop_url"))
        }
        mapped_urls = {
            normalise_url_path(row.get("website"))
            for row in rows
            if normalise_url_path(row.get("website"))
        }
        mapped_keys = {str(row.get("shop_key") or "").strip() for row in rows}
        catalog_candidates: List[Dict[str, str]] = []
        seen_candidate_urls: set[str] = set()
        for row in catalog_rows:
            shop_url = str(row.get("shop_url") or "").strip()
            url_key = normalise_url_path(shop_url)
            shop_key = derive_shop_key(row.get("name", ""), row.get("city", ""), shop_url)
            if (
                not url_key
                or url_key in seen_candidate_urls
                or url_key in mapped_urls
                or shop_key in mapped_keys
                or not parse_csv_bool(row.get("show_in_admin"), default=True)
                or parse_csv_bool(row.get("is_closed"), default=False)
            ):
                continue
            seen_candidate_urls.add(url_key)
            catalog_candidates.append(
                {
                    "name": str(row.get("name") or "").strip(),
                    "city": str(row.get("city") or "").strip(),
                    "address": str(row.get("address") or "").strip(),
                    "shop_url": shop_url,
                    "shop_key": shop_key,
                }
            )
        catalog_candidates.sort(
            key=lambda row: (row["city"].casefold(), row["name"].casefold())
        )
        city_map: Dict[str, Dict[str, str]] = {}
        for row in rows:
            slug = str(row.get("city_slug") or "").strip()
            if not slug:
                continue
            city_map.setdefault(
                slug,
                {
                    "name": str(row.get("city") or slug).strip(),
                    "province": str(row.get("province") or "").strip(),
                },
            )

        q_lower = q.casefold()
        shop_rows: List[Dict[str, Any]] = []
        logos_dir = os.path.join(app.config["BASE_DIR"], "images", "logos")
        for row in rows:
            haystack = " ".join(
                str(row.get(field) or "")
                for field in ("name", "city", "province", "postcode", "website", "shop_key")
            ).casefold()
            if q_lower and q_lower not in haystack:
                continue
            logo = str(row.get("logo") or "").strip()
            is_open = str(row.get("status") or "open").strip().lower() != "closed"
            catalog_linked = normalise_url_path(row.get("website")) in catalog_by_url
            shop_rows.append(
                {
                    **row,
                    "is_open": is_open,
                    "catalog_linked": catalog_linked,
                    "logo_exists": bool(
                        logo
                        and os.path.basename(logo) == logo
                        and os.path.isfile(os.path.join(logos_dir, logo))
                    ),
                }
            )
        shop_rows.sort(
            key=lambda row: (
                not bool(row["is_open"]),
                str(row.get("city") or "").casefold(),
                str(row.get("name") or "").casefold(),
            )
        )

        return Response(
            render_template_string(
                NATIONWIDE_SHOPS_TMPL,
                css=BASE_CSS,
                q=q,
                message=message,
                message_kind=message_kind,
                shop_rows=shop_rows,
                catalog_candidates=catalog_candidates,
                city_options=sorted(city_map.values(), key=lambda city: city["name"].casefold()),
                open_count=sum(
                    str(row.get("status") or "open").strip().lower() != "closed" for row in rows
                ),
                closed_count=sum(
                    str(row.get("status") or "open").strip().lower() == "closed" for row in rows
                ),
            )
        )

    @app.post("/shops/nationwide/add")
    def add_nationwide_shop() -> Response:
        """Turn on one csd.csv shop in the nationwide map and database export."""
        fieldnames, rows = read_master_location_catalog(app.config["BASE_DIR"])
        shop_url = (request.form.get("shop_url") or "").strip()
        _catalog_fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        catalog_row = find_row_by_url(catalog_rows, "shop_url", shop_url)
        if not catalog_row:
            return redirect(
                url_for("nationwide_shops", msg="Choose a shop from the active csd.csv catalogue.", kind="bad")
            )
        if (
            not parse_csv_bool(catalog_row.get("show_in_admin"), default=True)
            or parse_csv_bool(catalog_row.get("is_closed"), default=False)
        ):
            return redirect(
                url_for("nationwide_shops", msg="That catalogue shop is hidden or closed.", kind="bad")
            )

        if any(
            normalise_url_path(row.get("website")) == normalise_url_path(shop_url)
            for row in rows
        ):
            return redirect(
                url_for("nationwide_shops", q=catalog_row.get("name", ""), msg="That shop is already on the nationwide map.", kind="warn")
            )

        catalogue_values = {
            "name": catalog_row.get("name", ""),
            "city": catalog_row.get("city", ""),
            "province": request.form.get("province", ""),
            "lat": request.form.get("lat", ""),
            "lng": request.form.get("lng", ""),
            "logo": request.form.get("logo", ""),
            "address": catalog_row.get("address", ""),
            "postcode": request.form.get("postcode", ""),
            "website": shop_url,
        }
        try:
            cleaned = build_master_location_values(catalogue_values, rows)
        except ValueError as exc:
            return redirect(url_for("nationwide_shops", msg=str(exc), kind="bad"))

        shop_key = derive_shop_key(cleaned["name"], cleaned["city"], shop_url)
        if any(str(row.get("shop_key") or "").strip() == shop_key for row in rows):
            return redirect(
                url_for("nationwide_shops", msg="That catalogue link key is already used on the map.", kind="bad")
            )
        row = {field: "" for field in fieldnames}
        row.update(cleaned)
        row.update(
            {
                "shop_id": shop_key,
                "shop_key": shop_key,
                "visited": "n",
                "rating": "",
                "status": "open",
            }
        )
        rows.append(row)

        c = conn()
        try:
            upsert_catalog_shop_to_db(c, catalog_row)
            write_master_location_catalog(app.config["BASE_DIR"], fieldnames, rows)
            c.commit()
            export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        finally:
            c.close()

        logo = cleaned.get("logo", "")
        logo_missing = bool(
            logo
            and not os.path.isfile(os.path.join(app.config["BASE_DIR"], "images", "logos", logo))
        )
        message = f"{cleaned['name']} was turned on and linked to its database shop."
        kind = "good"
        if logo_missing:
            message += f" Add {logo} to images/logos/ for its picture to appear."
            kind = "warn"
        return redirect(url_for("nationwide_shops", q=cleaned["name"], msg=message, kind=kind))

    @app.post("/shops/nationwide/<shop_key>/edit")
    def edit_nationwide_shop(shop_key: str) -> Response:
        """Edit map details while keeping the shop's stable identity unchanged."""
        q = (request.form.get("q") or "").strip()
        fieldnames, rows = read_master_location_catalog(app.config["BASE_DIR"])
        row = next(
            (item for item in rows if str(item.get("shop_key") or "").strip() == shop_key),
            None,
        )
        if row is None:
            return redirect(url_for("nationwide_shops", q=q, msg="Nationwide shop not found.", kind="bad"))
        _catalog_fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        catalog_row = find_row_by_url(catalog_rows, "shop_url", row.get("website", ""))
        editable_values = dict(request.form)
        if catalog_row:
            editable_values.update(
                {
                    "name": catalog_row.get("name", ""),
                    "city": catalog_row.get("city", ""),
                    "address": catalog_row.get("address", ""),
                    "website": catalog_row.get("shop_url", ""),
                }
            )
        try:
            cleaned = build_master_location_values(
                editable_values,
                rows,
                current_shop_key=shop_key,
            )
        except ValueError as exc:
            return redirect(url_for("nationwide_shops", q=q or shop_key, msg=str(exc), kind="bad"))

        row.update(cleaned)
        row["shop_id"] = shop_key
        row["shop_key"] = shop_key
        if str(row.get("status") or "").strip().lower() not in {"open", "closed"}:
            row["status"] = "open"
        write_master_location_catalog(app.config["BASE_DIR"], fieldnames, rows)

        logo = cleaned.get("logo", "")
        logo_missing = bool(
            logo
            and not os.path.isfile(os.path.join(app.config["BASE_DIR"], "images", "logos", logo))
        )
        message = f"Saved map details for {cleaned['name']}."
        kind = "good"
        if logo_missing:
            message += f" {logo} is not yet in images/logos/."
            kind = "warn"
        return redirect(url_for("nationwide_shops", q=q or shop_key, msg=message, kind=kind))

    @app.post("/shops/nationwide/<shop_key>/status")
    def set_nationwide_shop_status(shop_key: str) -> Response:
        """Remove or restore a master shop without deleting its identity/history."""
        q = (request.form.get("q") or "").strip()
        action = (request.form.get("action") or "").strip().lower()
        if action not in {"close", "reopen"}:
            return redirect(url_for("nationwide_shops", q=q, msg="Unknown map action.", kind="bad"))

        fieldnames, rows = read_master_location_catalog(app.config["BASE_DIR"])
        row = next(
            (item for item in rows if str(item.get("shop_key") or "").strip() == shop_key),
            None,
        )
        if row is None:
            return redirect(url_for("nationwide_shops", q=q, msg="Nationwide shop not found.", kind="bad"))
        row["status"] = "closed" if action == "close" else "open"
        row["shop_id"] = shop_key
        write_master_location_catalog(app.config["BASE_DIR"], fieldnames, rows)
        verb = "removed from" if action == "close" else "restored to"
        return redirect(
            url_for(
                "nationwide_shops",
                q=q or shop_key,
                msg=f"{row.get('name') or shop_key} was {verb} the live map.",
            )
        )

    @app.get("/shops/coverage")
    def shop_coverage() -> Response:
        """Manage catalog visibility, closures, and map coverage from the app."""
        q = (request.args.get("q") or "").strip()
        message = (request.args.get("msg") or "").strip()
        message_kind = (request.args.get("kind") or "good").strip().lower()
        if message_kind not in {"good", "bad", "warn"}:
            message_kind = "good"

        catalog_fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        _master_fields, master_rows = read_master_location_catalog(app.config["BASE_DIR"])
        coverage = build_shop_coverage(catalog_rows, master_rows)

        q_lower = q.lower()
        catalog_matches: List[Dict[str, Any]] = []
        for row in catalog_rows:
            haystack = " ".join(
                [
                    row.get("name", ""),
                    row.get("city", ""),
                    row.get("shop_url", ""),
                ]
            ).lower()
            if q_lower and q_lower not in haystack:
                continue
            catalog_matches.append(
                {
                    **row,
                    "show_in_admin": parse_csv_bool(row.get("show_in_admin"), default=True),
                    "is_closed": parse_csv_bool(row.get("is_closed"), default=False),
                }
            )

        return Response(
            render_template_string(
                SHOP_COVERAGE_TMPL,
                css=BASE_CSS,
                q=q,
                message=message,
                message_kind=message_kind,
                coverage=coverage,
                catalog_matches=catalog_matches,
            )
        )

    @app.post("/shops/catalog/status")
    def catalog_shop_status() -> Response:
        """Update catalog visibility or closure state, then mirror it to DB/map."""
        shop_url = (request.form.get("shop_url") or "").strip()
        action = (request.form.get("action") or "").strip().lower()
        if action not in {"close", "reopen", "hide", "activate"}:
            return redirect(url_for("shop_coverage", msg="Unknown catalog action.", kind="bad"))

        fieldnames, rows = read_catalog_rows(app.config["SHOPS_CSV"])
        row = find_row_by_url(rows, "shop_url", shop_url)
        if not row:
            return redirect(url_for("shop_coverage", msg="Catalog shop not found.", kind="bad"))

        if action == "close":
            row["is_closed"] = "1"
        elif action == "reopen":
            row["is_closed"] = "0"
        elif action == "hide":
            row["show_in_admin"] = "0"
        elif action == "activate":
            row["show_in_admin"] = "1"

        write_catalog_rows(app.config["SHOPS_CSV"], fieldnames, rows)

        c = conn()
        try:
            sync_catalog_shop_to_db(c, row)
            c.commit()
            export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        finally:
            c.close()

        if action in {"close", "reopen"}:
            master_fields, master_rows = read_master_location_catalog(app.config["BASE_DIR"])
            catalog_key = derive_shop_key(
                row.get("name", ""),
                row.get("city", ""),
                row.get("shop_url", ""),
            )
            catalog_url_key = normalise_url_path(row.get("shop_url"))
            master_changed = False
            for master_row in master_rows:
                if (
                    str(master_row.get("shop_key") or "").strip() == catalog_key
                    or (
                        catalog_url_key
                        and normalise_url_path(master_row.get("website")) == catalog_url_key
                    )
                ):
                    master_row["status"] = "closed" if action == "close" else "open"
                    master_changed = True
            if master_changed:
                write_master_location_catalog(
                    app.config["BASE_DIR"], master_fields, master_rows
                )

            # Keep the legacy town files in step while older tools still consume them.
            location_tables = read_location_tables(app.config["BASE_DIR"])
            touched = sync_matching_map_rows_closed(
                location_tables,
                row.get("shop_url", ""),
                is_closed=(action == "close"),
            )
            for city in touched:
                map_fields, map_rows = location_tables[city]
                write_location_table(app.config["BASE_DIR"], city, map_fields, map_rows)

        verb = {
            "close": "marked closed",
            "reopen": "reopened",
            "hide": "hidden from the live catalog",
            "activate": "activated in the live catalog",
        }[action]
        return redirect(url_for("shop_coverage", msg=f"{row['name']} {verb}."))

    @app.post("/shops/catalog/create_from_map")
    def create_catalog_shop_from_map() -> Response:
        """Promote a map-only shop and open an editable manual menu for it."""
        city = (request.form.get("map_city") or "").strip()
        website = (request.form.get("website") or "").strip()
        name = (request.form.get("name") or "").strip()
        address = (request.form.get("address") or "").strip()

        if city not in DEFAULT_LOCATION_FILES:
            return redirect(url_for("shop_coverage", msg="Unknown map city.", kind="bad"))
        if not website or not name or not address:
            return redirect(
                url_for("shop_coverage", msg="Name, address, and website are required.", kind="bad")
            )

        fieldnames, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        if find_row_by_url(catalog_rows, "shop_url", website):
            return redirect(url_for("shop_coverage", msg="That shop already exists in the catalog.", kind="warn"))

        location_tables = read_location_tables(app.config["BASE_DIR"])
        map_fields, map_rows = location_tables[city]
        map_row = find_row_by_url(map_rows, "website", website)
        if not map_row:
            return redirect(url_for("shop_coverage", msg="Map shop not found.", kind="bad"))

        catalog_row = {field: "" for field in fieldnames}
        catalog_row.update(
            {
                "name": name,
                "city": city,
                "address": address,
                "shop_url": website,
                "show_in_admin": "1",
                "is_closed": "0",
            }
        )
        catalog_rows.append(catalog_row)
        write_catalog_rows(app.config["SHOPS_CSV"], fieldnames, catalog_rows)

        map_row["name"] = name
        menu_shop_key = derive_shop_key(name, city, website)
        ensure_field(map_fields, map_rows, "menu_shop_key", "")
        if not (map_row.get("shop_key") or "").strip():
            map_row["shop_key"] = menu_shop_key
        map_row["menu_shop_key"] = menu_shop_key
        write_location_table(app.config["BASE_DIR"], city, map_fields, map_rows)

        c = conn()
        try:
            shop_id = upsert_catalog_shop_to_db(c, catalog_row)
            ensure_manual_menu_record(c, shop_id, website)
            c.commit()
            export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        finally:
            c.close()

        return redirect(
            url_for(
                "shop_view",
                shop_id=shop_id,
                msg=f"{name} added to the catalog. Enter its current menu, then finish it to publish the offerings.",
            )
        )

    @app.post("/shops/map/status")
    def map_shop_status() -> Response:
        """Mark a map row closed or reopened."""
        city = (request.form.get("map_city") or "").strip()
        website = (request.form.get("website") or "").strip()
        action = (request.form.get("action") or "").strip().lower()
        if city not in DEFAULT_LOCATION_FILES or action not in {"close", "reopen"}:
            return redirect(url_for("shop_coverage", msg="Unknown map action.", kind="bad"))

        location_tables = read_location_tables(app.config["BASE_DIR"])
        fieldnames, rows = location_tables[city]
        row = find_row_by_url(rows, "website", website)
        if not row:
            return redirect(url_for("shop_coverage", msg="Map shop not found.", kind="bad"))

        row["Closed"] = csv_bool(action == "close", style="yn")
        write_location_table(app.config["BASE_DIR"], city, fieldnames, rows)

        verb = "marked closed" if action == "close" else "reopened"
        return redirect(url_for("shop_coverage", msg=f"{row['name']} {verb} on the map."))

    @app.post("/shops/map/backfill_keys")
    def backfill_map_shop_keys() -> Response:
        """Fill missing map shop_key values wherever the catalog gives a safe URL match."""
        _catalog_fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        location_tables = read_location_tables(app.config["BASE_DIR"])
        changed = backfill_location_shop_keys(catalog_rows, location_tables)
        for city, (fieldnames, rows) in location_tables.items():
            write_location_table(app.config["BASE_DIR"], city, fieldnames, rows)
        return redirect(url_for("shop_coverage", msg=f"Repaired {changed} map link key{'s' if changed != 1 else ''}."))

    @app.post("/shops/map/add")
    def add_catalog_shop_to_map() -> Response:
        """Add a live catalog shop to the matching city map CSV."""
        shop_url = (request.form.get("shop_url") or "").strip()
        lat_raw = (request.form.get("lat") or "").strip()
        lng_raw = (request.form.get("lng") or "").strip()
        logo = (request.form.get("logo") or "").strip()

        try:
            lat = float(lat_raw)
            lng = float(lng_raw)
        except ValueError:
            return redirect(url_for("shop_coverage", msg="Latitude and longitude must be numbers.", kind="bad"))
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return redirect(url_for("shop_coverage", msg="Latitude or longitude is out of range.", kind="bad"))

        _catalog_fields, catalog_rows = read_catalog_rows(app.config["SHOPS_CSV"])
        catalog_row = find_row_by_url(catalog_rows, "shop_url", shop_url)
        if not catalog_row:
            return redirect(url_for("shop_coverage", msg="Catalog shop not found.", kind="bad"))
        if catalog_row.get("city") not in DEFAULT_LOCATION_FILES:
            return redirect(
                url_for(
                    "shop_coverage",
                    msg=f"{catalog_row['city']} does not have a live map CSV configured yet.",
                    kind="bad",
                )
            )

        city = catalog_row["city"]
        location_tables = read_location_tables(app.config["BASE_DIR"])
        fieldnames, rows = location_tables[city]
        if find_row_by_url(rows, "website", catalog_row.get("shop_url", "")):
            return redirect(url_for("shop_coverage", msg="That shop already exists on the map.", kind="warn"))

        row = {field: "" for field in fieldnames}
        row.update(
            {
                "name": catalog_row["name"],
                "lat": str(lat),
                "lng": str(lng),
                "website": catalog_row["shop_url"],
                "shop_key": derive_shop_key(
                    catalog_row.get("name", ""),
                    catalog_row.get("city", ""),
                    catalog_row.get("shop_url", ""),
                ),
                "logo": logo,
                "visited": "n",
                "rating": "",
                "Coffeeshop": "y",
                "Closed": "n",
            }
        )
        base_fields = {"name", "lat", "lng", "website", "logo", "visited", "rating", "Coffeeshop", "Closed"}
        for field in fieldnames:
            if field not in base_fields and not row[field]:
                row[field] = "n"
        rows.append(row)
        write_location_table(app.config["BASE_DIR"], city, fieldnames, rows)

        return redirect(url_for("shop_coverage", msg=f"{catalog_row['name']} added to the {city} map."))

    @app.get("/database")
    def database_explorer() -> Response:
        """Serve the static strain/database explorer."""
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database.html")
        if not os.path.exists(path):
            return Response("database.html not found.", status=404)
        return send_file(path, mimetype="text/html", as_attachment=False)

    def send_json_snapshot(snapshot_name: str) -> Response:
        """Serve exported JSON snapshots for the static explorer."""
        allowed = {
            "shops",
            "shop_lookup",
            "strains",
            "active_offerings",
            "menu_entries",
            "strain_index",
            "updates",
            "home_summary",
            "price_history",
            "price_history_shops",
            "manifest",
        }
        if snapshot_name not in allowed:
            return Response("Not found", status=404)
        path = os.path.join(app.config["JSON_EXPORT_DIR"], f"{snapshot_name}.json")
        if not os.path.exists(path):
            return Response("JSON snapshot not found. Export JSON first.", status=404)
        return send_file(path, mimetype="application/json", as_attachment=False)

    @app.get("/<snapshot_name>.json")
    def static_json_snapshot(snapshot_name: str) -> Response:
        return send_json_snapshot(snapshot_name)

    @app.get("/database/<snapshot_name>.json")
    def static_database_json_snapshot(snapshot_name: str) -> Response:
        return send_json_snapshot(snapshot_name)

    @app.get("/database/locations/<path:location_path>")
    def static_database_location_asset(location_path: str) -> Response:
        """Serve city location CSV/index files for standalone pages."""
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), DEFAULT_DATABASE_DIR, "locations")
        path = os.path.abspath(os.path.join(root, location_path))
        if not path.startswith(os.path.abspath(root) + os.sep) or not os.path.exists(path):
            return Response("Not found", status=404)
        mimetype = "application/json" if path.endswith(".json") else "text/csv"
        return send_file(path, mimetype=mimetype, as_attachment=False)

    @app.get("/images/<path:image_path>")
    def static_image_asset(image_path: str) -> Response:
        """Serve small static image assets used by standalone pages."""
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images")
        path = os.path.abspath(os.path.join(root, image_path))
        if not path.startswith(os.path.abspath(root) + os.sep) or not os.path.exists(path):
            return Response("Not found", status=404)
        return send_file(path, as_attachment=False)

    @app.get("/start")
    def start() -> Response:
        """Go to first new menu, or queue if none."""
        c = conn()
        ids = get_queue_ids(c)
        c.close()
        if not ids:
            return redirect(url_for("queue"))
        return redirect(url_for("shop_view", shop_id=ids[0]))

    @app.post("/check_menus")
    def check_menus() -> Response:
        """Run the scraper to check for new menus."""
        shops_csv = app.config["SHOPS_CSV"]
        menus_dir = app.config["MENUS_DIR"]
        scraper_path = app.config["SCRAPER_PATH"]

        if not os.path.exists(shops_csv):
            result = {
                "ok": False,
                "returncode": None,
                "stdout": "",
                "stderr": f"Shops CSV not found: {shops_csv}",
                "duration_s": 0.0,
                "summary": {"new": 0, "unchanged": 0, "errors": 1},
            }
        elif not os.path.exists(scraper_path):
            result = {
                "ok": False,
                "returncode": None,
                "stdout": "",
                "stderr": f"Scraper script not found: {scraper_path}",
                "duration_s": 0.0,
                "summary": {"new": 0, "unchanged": 0, "errors": 1},
            }
        else:
            preflight_errors = scrape_preflight_errors(app.config["DB_PATH"], shops_csv, app.config["BASE_DIR"])
            if preflight_errors:
                result = {
                    "ok": False,
                    "returncode": None,
                    "stdout": "",
                    "stderr": "Scrape preflight blocked this run:\n- " + "\n- ".join(preflight_errors),
                    "duration_s": 0.0,
                    "summary": {"new": 0, "unchanged": 0, "errors": 1},
                    "backup_path": "",
                }
            else:
                try:
                    backup_path = backup_db_before_scrape(app.config["DB_PATH"], app.config["BASE_DIR"])
                    result = run_scrape_update(
                        scraper_path=scraper_path,
                        shops_csv=shops_csv,
                        db_path=app.config["DB_PATH"],
                        out_dir=menus_dir,
                        cwd=app.config["BASE_DIR"],
                    )
                    result["backup_path"] = backup_path
                except Exception as exc:
                    result = {
                        "ok": False,
                        "returncode": None,
                        "stdout": "",
                        "stderr": f"Could not create pre-scrape backup: {exc}",
                        "duration_s": 0.0,
                        "summary": {"new": 0, "unchanged": 0, "errors": 1},
                        "backup_path": "",
                    }

        c = conn()
        try:
            menu_counts = get_menu_counts(c, only_visible=True)
            if result.get("ok"):
                export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        finally:
            c.close()

        return Response(
            render_template_string(
                CHECK_TMPL,
                css=BASE_CSS,
                result=result,
                menu_counts=menu_counts,
                shops_csv=shops_csv,
                menus_dir=menus_dir,
                db_path=app.config["DB_PATH"],
            )
        )

    @app.post("/export_json")
    def export_json_route() -> Response:
        """Export JSON snapshots to disk for static clients."""
        out_dir = app.config["JSON_EXPORT_DIR"]
        c = conn()
        try:
            manifest = export_json_snapshot(c, out_dir)
        finally:
            c.close()

        counts = manifest.get("counts", {})
        msg = (
            f"JSON exported to {out_dir} "
            f"(shops={counts.get('shops', 0)}, strains={counts.get('strains', 0)}, "
            f"active_offerings={counts.get('active_offerings', 0)})."
        )
        checks = int(counts.get("price_checks", 0) or 0)
        if checks:
            msg = f"{msg} {checks} price{'s' if checks != 1 else ''} need checking: see Price checks."
        msg = f"{msg} {manifest.get('static_pages', '')}".strip()
        return redirect(url_for("main_menu", msg=msg))

    @app.post("/watch/update")
    def update_watch() -> Response:
        """Build the BFWatch menu pack and optionally upload it over USB."""
        action = (request.form.get("action") or "build").strip().lower()
        if action not in {"build", "dry-run", "upload"}:
            return redirect(url_for("main_menu", msg="Unknown BUD//WATCH action."))
        port = (request.form.get("port") or "").strip()
        locations_path = os.path.join(
            app.config["BASE_DIR"],
            DEFAULT_DATABASE_DIR,
            "locations",
            DEFAULT_LOCATION_FILES["Amsterdam"],
        )
        result = run_watch_update(
            app.config["WATCH_DIR"],
            app.config["DB_PATH"],
            locations_path,
            upload=action in {"dry-run", "upload"},
            dry_run=action == "dry-run",
            port=port,
        )
        return Response(
            render_template_string(
                WATCH_UPDATE_TMPL,
                css=BASE_CSS,
                result=result,
                watch_dir=app.config["WATCH_DIR"],
            )
        )

    def queue_rows(c: sqlite3.Connection) -> List[Dict[str, Any]]:
        """Every visible menu with its posted date and age: new, then errors, then oldest menu first."""
        today = datetime.now(timezone.utc).date()
        rows = c.execute(
            """
            SELECT s.id, s.name, s.city, m.fetched_at_utc, m.status, m.source_menu_date
            FROM shops s
            JOIN menus m ON m.shop_id = s.id
            WHERE m.status IN ('new', 'error', 'processed')
              AND COALESCE(s.show_in_admin, 1) = 1
              AND COALESCE(s.is_closed, 0) = 0;
            """
        ).fetchall()
        items = []
        for row in rows:
            posted = parse_iso_date(row["source_menu_date"])
            old = row["status"] == "processed" and price_checks.is_old_menu(posted, today)
            items.append({
                **dict(row),
                "posted": posted,
                "age_days": (today - posted).days if posted else None,
                "old": old,
                "attention": row["status"] in ("new", "error") or old,
            })
        status_rank = {"new": 0, "error": 1}
        items.sort(key=lambda item: (status_rank.get(item["status"], 2), item["posted"] is None,
                                     item["posted"] or today, item["city"], item["name"]))
        return items

    @app.get("/queue")
    def queue() -> Response:
        """Menus that need attention (new, errors, over a year old), or every menu with ?view=all."""
        view = "all" if request.args.get("view") == "all" else "attention"
        c = conn()
        items = queue_rows(c)
        c.close()
        counts = {
            "new": sum(1 for item in items if item["status"] == "new"),
            "error": sum(1 for item in items if item["status"] == "error"),
            "old": sum(1 for item in items if item["old"]),
            "current": sum(1 for item in items if item["status"] == "processed" and not item["old"]),
            "attention": sum(1 for item in items if item["attention"]),
            "all": len(items),
        }
        shown = items if view == "all" else [item for item in items if item["attention"]]
        return Response(render_template_string(QUEUE_TMPL, css=BASE_CSS, rows=shown, counts=counts, view=view))

    @app.get("/publish")
    def publish_page() -> Response:
        """Publishing status and the log of the latest upload."""
        base_dir = app.config["BASE_DIR"]
        return Response(render_template_string(
            PUBLISH_TMPL, css=BASE_CSS, running=publish_running(base_dir),
            last=last_publish_outcome(base_dir), log_text="\n".join(publish_log(base_dir)),
            message=request.args.get("msg", ""),
        ))

    @app.get("/publish/status")
    def publish_status_json() -> Response:
        return jsonify(publish_status(app.config["BASE_DIR"]))

    @app.post("/publish")
    def publish_start() -> Response:
        started = start_publish(app.config["BASE_DIR"])
        message = "Publishing started." if started else "A publish is already running."
        return redirect(url_for("publish_page", msg=message))

    @app.get("/strains/consolidate")
    def strain_consolidate() -> Response:
        """UI for consolidating duplicate/incorrect strain names."""
        q = (request.args.get("q") or "").strip()
        msg = (request.args.get("msg") or "").strip()
        message_kind = (request.args.get("kind") or "good").strip().lower()
        if message_kind not in {"good", "bad", "warn"}:
            message_kind = "good"

        limit_raw = (request.args.get("limit") or "200").strip()
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = 200
        limit = max(20, min(limit, 1000))

        c = conn()
        rows, total_matches = list_strains_for_consolidation(c, q=q, limit=limit)
        c.close()

        canonical_seed = q
        return Response(
            render_template_string(
                STRAIN_CONSOLIDATE_TMPL,
                css=BASE_CSS,
                q=q,
                limit=limit,
                rows=rows,
                total_matches=total_matches,
                canonical_seed=canonical_seed,
                message=msg,
                message_kind=message_kind,
            )
        )

    @app.post("/strains/consolidate")
    def strain_consolidate_post() -> Response:
        """Merge selected strains into one canonical name."""
        q = (request.form.get("q") or "").strip()
        canonical_name = (request.form.get("canonical_name") or "").strip()
        selected_ids = normalise_entry_ids(request.form.getlist("strain_ids"))

        limit_raw = (request.form.get("limit") or "200").strip()
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = 200
        limit = max(20, min(limit, 1000))

        canonical_norm, canonical_disp = normalise_strain_name(canonical_name)
        if not canonical_norm:
            return redirect(
                url_for(
                    "strain_consolidate",
                    q=q,
                    limit=limit,
                    msg="Canonical name cannot be blank.",
                    kind="bad",
                )
            )

        if not selected_ids:
            return redirect(
                url_for(
                    "strain_consolidate",
                    q=q or canonical_disp,
                    limit=limit,
                    msg="Select at least one strain row to consolidate.",
                    kind="bad",
                )
            )

        c = conn()
        placeholders = ", ".join(["?"] * len(selected_ids))
        existing_rows = c.execute(
            f"SELECT id FROM strains WHERE id IN ({placeholders});",
            selected_ids,
        ).fetchall()
        existing_ids = sorted({int(r["id"]) for r in existing_rows})
        missing_ids = sorted(set(selected_ids) - set(existing_ids))

        if not existing_ids:
            c.close()
            return redirect(
                url_for(
                    "strain_consolidate",
                    q=q or canonical_disp,
                    limit=limit,
                    msg="Selected strains were not found (they may have already been merged).",
                    kind="bad",
                )
            )

        applied = 0
        failures: List[str] = []

        for strain_id in existing_ids:
            ok, _resulting_id, detail = rename_or_merge_strain_id(c, strain_id, canonical_disp)
            if ok:
                applied += 1
            else:
                failures.append(f"#{strain_id}: {detail}")
        c.close()

        if failures and applied == 0:
            msg = f"No changes applied. First error: {failures[0]}"
            kind = "bad"
        elif failures:
            msg = f"Applied {applied} change(s), but {len(failures)} failed. First error: {failures[0]}"
            kind = "warn"
        else:
            msg = f"Consolidated {applied} strain row(s) into '{canonical_disp}'."
            kind = "good"

        if missing_ids:
            msg += f" Skipped missing IDs: {', '.join(str(i) for i in missing_ids)}."
            if kind == "good":
                kind = "warn"

        return redirect(
            url_for(
                "strain_consolidate",
                q=q or canonical_disp,
                limit=limit,
                msg=msg,
                kind=kind,
            )
        )

    @app.get("/browse")
    def browse() -> Response:
        """Browse core database tables."""
        table_key = (request.args.get("table") or "shops").strip()
        if table_key not in browse_specs:
            table_key = "shops"

        q = (request.args.get("q") or "").strip()
        limit_raw = (request.args.get("limit") or "200").strip()
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = 200
        limit = max(1, min(limit, 1000))

        spec = browse_specs[table_key]
        sql = spec["sql"]
        params: List[object] = []
        where_parts = list(spec.get("where", []))
        if q:
            like = f"%{q}%"
            where_parts.append("(" + " OR ".join([f"{col} LIKE ?" for col in spec["search_cols"]]) + ")")
            params.extend([like] * len(spec["search_cols"]))

        if where_parts:
            sql = f"{sql} WHERE {' AND '.join(where_parts)}"

        sql = f"{sql} ORDER BY {spec['order_by']} LIMIT ?"
        params.append(limit)

        c = conn()
        rows = c.execute(sql, params).fetchall()
        c.close()

        table_list = [{"key": k, "label": v["label"]} for k, v in browse_specs.items()]

        return Response(
            render_template_string(
                BROWSE_TMPL,
                css=BASE_CSS,
                tables=table_list,
                table_key=table_key,
                table_label=spec["label"],
                q=q,
                limit=limit,
                columns=spec["columns"],
                rows=rows,
                row_count=len(rows),
            )
        )

    @app.get("/strain_lookup")
    def strain_lookup() -> Response:
        """Find shops carrying a given strain (active offerings)."""
        q = (request.args.get("q") or "").strip()
        limit_raw = (request.args.get("limit") or "300").strip()
        try:
            limit = int(limit_raw)
        except ValueError:
            limit = 300
        limit = max(1, min(limit, 1500))

        rows: List[sqlite3.Row] = []
        if q:
            like = f"%{q.lower()}%"
            c = conn()
            rows = c.execute(
                """
                SELECT so.shop_id,
                       st.name_display AS strain,
                       s.name AS shop,
                       s.city AS city,
                       so.grower,
                       so.price_currency, so.price_amount, so.price_unit,
                       so.package_price_amount, so.package_weight_g,
                       so.base_type, so.is_cali,
                       so.last_seen_at_utc
                FROM shop_offerings so
                JOIN strains st ON st.id = so.strain_id
                JOIN shops s ON s.id = so.shop_id
                WHERE so.status = 'active'
                  AND COALESCE(s.show_in_admin, 1) = 1
                  AND COALESCE(s.is_closed, 0) = 0
                  AND LOWER(st.name_display) LIKE ?
                ORDER BY st.name_display, s.city, s.name
                LIMIT ?;
                """,
                (like, limit),
            ).fetchall()
            c.close()

        unique_shops = len({int(r["shop_id"]) for r in rows}) if rows else 0
        return Response(
            render_template_string(
                STRAIN_LOOKUP_TMPL,
                css=BASE_CSS,
                q=q,
                limit=limit,
                rows=rows,
                row_count=len(rows),
                unique_shops=unique_shops,
            )
        )

    @app.get("/shop/<int:shop_id>/digitised")
    def digitised_shop_menu(shop_id: int) -> Response:
        """Read-only digitised menu and offerings for a shop."""
        c = conn()
        shop = c.execute(
            """
            SELECT id, name, city
            FROM shops
            WHERE id = ?
              AND COALESCE(show_in_admin, 1) = 1
              AND COALESCE(is_closed, 0) = 0;
            """,
            (shop_id,),
        ).fetchone()
        if not shop:
            c.close()
            return Response("Shop not found or not currently available.", status=404)

        menu_rows = c.execute(
            """
            SELECT st.name_display AS strain,
                   me.base_type, me.is_cali,
                   me.grower,
                   me.price_currency, me.price_amount, me.price_unit,
                   me.package_price_amount, me.package_weight_g,
                   me.notes
            FROM menu_entries me
            JOIN strains st ON st.id = me.strain_id
            WHERE me.shop_id = ?
            ORDER BY st.name_display;
            """,
            (shop_id,),
        ).fetchall()

        offering_rows = c.execute(
            """
            SELECT st.name_display AS strain,
                   so.status,
                   so.base_type, so.is_cali,
                   so.grower,
                   so.price_currency, so.price_amount, so.price_unit,
                   so.package_price_amount, so.package_weight_g,
                   so.last_seen_at_utc,
                   so.notes
            FROM shop_offerings so
            JOIN strains st ON st.id = so.strain_id
            WHERE so.shop_id = ?
              AND so.status = 'active'
            ORDER BY st.name_display;
            """,
            (shop_id,),
        ).fetchall()
        c.close()

        return Response(
            render_template_string(
                SHOP_DIGITISED_TMPL,
                css=BASE_CSS,
                shop_id=shop_id,
                shop_name=shop["name"],
                city=shop["city"],
                menu_rows=menu_rows,
                offering_rows=offering_rows,
            )
        )

    @app.get("/shop/<int:shop_id>")
    def shop_view(shop_id: int) -> Response:
        """Main shop view."""
        message = request.args.get("msg", "")
        c = conn()
        current_shop = c.execute(
            """
            SELECT id
            FROM shops
            WHERE id = ?
              AND COALESCE(show_in_admin, 1) = 1
              AND COALESCE(is_closed, 0) = 0;
            """,
            (shop_id,),
        ).fetchone()
        if not current_shop:
            c.close()
            return Response("Shop not found or not currently available.", status=404)
        ctx = get_shop_page_context(c, shop_id)
        c.close()
        if not ctx:
            return Response("Shop not found (or no menu record).", status=404)
        ctx["message"] = message
        return Response(render_template_string(PAGE_TMPL, css=BASE_CSS, **ctx))

    @app.get("/shop/<int:shop_id>/menu_file")
    def serve_menu_file(shop_id: int) -> Response:
        """Serve one locally-downloaded image from the current menu."""
        try:
            image_index = max(0, int(request.args.get("image_index", "0")))
        except ValueError:
            image_index = 0
        c = conn()
        row = c.execute(
            """
            SELECT CASE
                     WHEN EXISTS (SELECT 1 FROM menu_images existing WHERE existing.menu_id = m.id)
                       THEN mi.local_path
                     ELSE m.local_path
                   END AS local_path
            FROM menus m
            JOIN shops s ON s.id = m.shop_id
            LEFT JOIN menu_images mi
              ON mi.menu_id = m.id
             AND mi.position = ?
            WHERE m.shop_id = ?
              AND COALESCE(s.show_in_admin, 1) = 1
              AND COALESCE(s.is_closed, 0) = 0;
            """,
            (image_index, shop_id),
        ).fetchone()
        c.close()
        if not row:
            return Response("Not found", status=404)
        path = row["local_path"] or ""
        if not path or not os.path.exists(path):
            return Response("File not found", status=404)
        return send_file(path, as_attachment=False, download_name=os.path.basename(path))

    @app.post("/shop/<int:shop_id>/add")
    def add_entry(shop_id: int) -> Response:
        """Add or update a current menu entry."""
        strain_name = request.form.get("strain_name", "")
        base_type = request.form.get("base_type", "")
        is_cali = (request.form.get("is_cali") == "1")
        is_legal = (request.form.get("is_legal") == "1")
        consolidate_type = (request.form.get("consolidate_type") == "1")
        grower_choice = request.form.get("grower_choice", "")
        grower_custom = request.form.get("grower_custom", "")
        price_currency = request.form.get("price_currency", DEFAULT_CURRENCY)
        package_price_amount = request.form.get("package_price_amount", "")
        package_weight_choice = request.form.get("package_weight_choice", "1")
        package_weight_custom = request.form.get("package_weight_custom", "")
        notes = request.form.get("notes", "")

        c = conn()
        _ok, msg = add_or_update_menu_entry(
            c,
            shop_id,
            strain_name,
            base_type,
            is_cali,
            is_legal,
            grower_choice,
            grower_custom,
            price_currency,
            package_price_amount,
            package_weight_choice,
            package_weight_custom,
            notes,
            consolidate_type=consolidate_type,
        )
        c.close()
        return redirect(url_for("shop_view", shop_id=shop_id, msg=msg))

    @app.get("/shop/<int:shop_id>/finish")
    def finish_menu(shop_id: int) -> Response:
        """Finish menu: reconcile offerings + mark menu processed + go next."""
        allow_empty = (request.args.get("allow_empty", "0") == "1")
        allow_mass = (request.args.get("allow_mass", "0") == "1")
        c = conn()

        menu_entry_count = count_menu_entries_for_shop(c, shop_id)
        active_offering_count = count_active_offerings_for_shop(c, shop_id)
        active_unlocked_count = count_active_unlocked_offerings_for_shop(c, shop_id)
        would_auto_discontinue = count_would_auto_discontinue_for_shop(c, shop_id)

        if menu_entry_count == 0 and active_offering_count > 0 and not allow_empty:
            c.close()
            return redirect(
                url_for(
                    "shop_view",
                    shop_id=shop_id,
                    msg=(
                        "No current menu entries yet. Finishing now would discontinue all active offerings. "
                        "Use 'Load active offerings' first, or use 'Finish empty' to confirm."
                    ),
                )
            )

        if (
            menu_entry_count > 0
            and active_unlocked_count >= 5
            and would_auto_discontinue == active_unlocked_count
            and not allow_mass
        ):
            c.close()
            return redirect(
                url_for(
                    "shop_view",
                    shop_id=shop_id,
                    msg=(
                        f"Safety stop: finishing now would auto-discontinue all {would_auto_discontinue} active offerings. "
                        "Review entries, then use the confirm finish button."
                    ),
                )
            )

        reconcile_offerings_for_shop(c, shop_id)
        mark_menu_processed(c, shop_id)
        export_json_snapshot(c, app.config["JSON_EXPORT_DIR"])
        _prev_id, next_id = get_prev_next_new(c, shop_id)
        c.close()

        if next_id is None:
            return redirect(url_for("queue"))
        if menu_entry_count == 0 and active_offering_count > 0 and allow_empty:
            return redirect(
                url_for(
                    "shop_view",
                    shop_id=next_id,
                    msg="Menu processed as empty. All previously active offerings were discontinued. Next →",
                )
            )
        return redirect(url_for("shop_view", shop_id=next_id, msg="Menu processed. Next →"))

    @app.get("/shop/<int:shop_id>/next")
    def next_shop(shop_id: int) -> Response:
        """Go to next shop in the NEW queue."""
        c = conn()
        _prev_id, next_id = get_prev_next_new(c, shop_id)
        c.close()
        if next_id is None:
            return redirect(url_for("queue"))
        return redirect(url_for("shop_view", shop_id=next_id))

    @app.get("/shop/<int:shop_id>/prev")
    def prev_shop(shop_id: int) -> Response:
        """Go to previous shop in the NEW queue."""
        c = conn()
        prev_id, _next_id = get_prev_next_new(c, shop_id)
        c.close()
        if prev_id is None:
            return redirect(url_for("shop_view", shop_id=shop_id, msg="Already at first new menu (or not in queue)."))
        return redirect(url_for("shop_view", shop_id=prev_id))

    @app.get("/shop/<int:shop_id>/entry/<int:entry_id>/edit")
    def edit_entry_get(shop_id: int, entry_id: int) -> Response:
        """Render edit page for a current menu entry (by entry_id)."""
        message = request.args.get("msg", "")
        c = conn()
        shop_row = c.execute("SELECT id, name, city FROM shops WHERE id = ?;", (shop_id,)).fetchone()
        entry = get_menu_entry_row(c, shop_id, entry_id)
        known_growers = get_known_growers(c)
        grower_cali = get_grower_cali(c)
        c.close()
        if not shop_row or not entry:
            return Response("Entry not found", status=404)

        return Response(
            render_template_string(
                EDIT_TMPL,
                css=BASE_CSS,
                shop_id=shop_id,
                shop_name=shop_row["name"],
                city=shop_row["city"],
                entry=entry,
                unit=DEFAULT_UNIT,
                known_growers=known_growers,
                grower_cali=grower_cali,
                known_package_weights=KNOWN_PACKAGE_WEIGHTS,
                message=message,
            )
        )

    @app.post("/shop/<int:shop_id>/entry/<int:entry_id>/edit")
    def edit_entry_post(shop_id: int, entry_id: int) -> Response:
        """Apply edits to a current menu entry (by entry_id).

        If save fails, we re-render the edit page with the user's submitted values
        preserved (so it doesn't "snap back" to DB state).
        """
        strain_name = request.form.get("strain_name", "")
        base_type = request.form.get("base_type", "")
        is_cali = (request.form.get("is_cali") == "1")
        is_legal = (request.form.get("is_legal") == "1")
        grower_choice = request.form.get("grower_choice", "")
        grower_custom = request.form.get("grower_custom", "")
        price_currency = request.form.get("price_currency", DEFAULT_CURRENCY)
        package_price_amount = request.form.get("package_price_amount", "")
        package_weight_choice = request.form.get("package_weight_choice", "1")
        package_weight_custom = request.form.get("package_weight_custom", "")
        notes = request.form.get("notes", "")

        c = conn()
        shop_row = c.execute("SELECT id, name, city FROM shops WHERE id = ?;", (shop_id,)).fetchone()
        known_growers = get_known_growers(c)
        grower_cali = get_grower_cali(c)

        try:
            ok, msg = update_menu_entry_by_id(
                c,
                shop_id=shop_id,
                entry_id=entry_id,
                new_strain_name=strain_name,
                base_type=base_type,
                is_cali=is_cali,
                is_legal=is_legal,
                grower_choice=grower_choice,
                grower_custom=grower_custom,
                price_currency=price_currency,
                package_price_amount_text=package_price_amount,
                package_weight_choice=package_weight_choice,
                package_weight_custom=package_weight_custom,
                notes=notes,
            )
        except Exception as e:
            ok, msg = False, f"Save failed: {e}"

        if not shop_row:
            c.close()
            return Response("Shop not found.", status=404)

        if not ok:
            # Preserve user inputs in the edit form
            try:
                package_price_amount_float = parse_price_amount(package_price_amount)
            except Exception:
                package_price_amount_float = 0.0
            try:
                package_weight_g_float = resolve_package_weight(package_weight_choice, package_weight_custom)
            except Exception:
                package_weight_g_float = 1.0
            grower_value = resolve_grower(grower_choice, grower_custom)
            price_amount_float = (
                normalised_price_per_gram(package_price_amount_float, package_weight_g_float)
                if package_price_amount_float > 0 and package_weight_g_float > 0
                else 0.0
            )

            attempted_entry = {
                "entry_id": entry_id,
                "strain_name": strain_name,
                "base_type": base_type,
                "is_cali": 1 if is_cali else 0,
                "is_legal": 1 if is_legal else 0,
                "grower": grower_value,
                "price_currency": price_currency,
                "price_amount": price_amount_float,
                "price_unit": DEFAULT_UNIT,
                "package_price_amount": package_price_amount_float,
                "package_weight_g": package_weight_g_float,
                "notes": notes,
            }
            c.close()
            return Response(
                render_template_string(
                    EDIT_TMPL,
                    css=BASE_CSS,
                    shop_id=shop_id,
                    shop_name=shop_row["name"],
                    city=shop_row["city"],
                    entry=attempted_entry,
                    unit=DEFAULT_UNIT,
                    known_growers=known_growers,
                    grower_cali=grower_cali,
                    known_package_weights=KNOWN_PACKAGE_WEIGHTS,
                    message=msg,
                )
            )

        c.close()
        return redirect(url_for("shop_view", shop_id=shop_id, msg=msg))

    @app.post("/shop/<int:shop_id>/load_active")
    def load_active_to_entries(shop_id: int) -> Response:
        """Replace current menu entries with active offerings for this shop."""
        c = conn()
        active_count = count_active_offerings_for_shop(c, shop_id)
        if active_count == 0:
            c.close()
            return redirect(url_for("shop_view", shop_id=shop_id, msg="No active offerings found to load."))

        replaced = count_menu_entries_for_shop(c, shop_id)
        loaded = load_menu_entries_from_active_offerings(c, shop_id, replace=True)
        c.close()
        return redirect(
            url_for(
                "shop_view",
                shop_id=shop_id,
                msg=(
                    f"Loaded {loaded} active offerings into current entries (replaced {replaced}). "
                    "Now remove/edit what changed, then finish menu."
                ),
            )
        )

    @app.post("/shop/<int:shop_id>/entry/<int:entry_id>/delete")
    def delete_entry_route(shop_id: int, entry_id: int) -> Response:
        """Delete a current menu entry (by entry_id)."""
        c = conn()
        delete_menu_entry_by_id(c, shop_id, entry_id)
        c.close()
        return redirect(url_for("shop_view", shop_id=shop_id, msg="Entry deleted."))

    @app.post("/shop/<int:shop_id>/entries/delete_selected")
    def delete_selected_entries(shop_id: int) -> Response:
        """Bulk-delete selected current menu entries."""
        ids = request.form.getlist("entry_ids")
        c = conn()
        removed = delete_menu_entries_by_ids(c, shop_id, ids)
        c.close()
        if removed <= 0:
            msg = "No entries selected."
        elif removed == 1:
            msg = "Removed 1 entry."
        else:
            msg = f"Removed {removed} entries."
        return redirect(url_for("shop_view", shop_id=shop_id, msg=msg))

    @app.post("/shop/<int:shop_id>/entries/keep_selected")
    def keep_selected_entries(shop_id: int) -> Response:
        """Keep only selected current menu entries for this shop."""
        ids = request.form.getlist("entry_ids")
        c = conn()
        summary = keep_only_menu_entries_by_ids(c, shop_id, ids)
        c.close()

        if summary["before"] <= 0:
            msg = "No entries to update."
        elif summary["after"] <= 0:
            msg = "Kept none. Removed all current entries."
        elif summary["removed"] <= 0:
            msg = f"Kept all {summary['after']} selected entries (nothing removed)."
        else:
            msg = f"Kept {summary['after']} selected entries. Removed {summary['removed']}."
        return redirect(url_for("shop_view", shop_id=shop_id, msg=msg))

    @app.post("/shop/<int:shop_id>/offerings/status")
    def update_offering_statuses(shop_id: int) -> Response:
        """Bulk-update offering statuses from the status list radio controls."""
        c = conn()
        rows = c.execute(
            """
            SELECT id AS offering_id, status
            FROM shop_offerings
            WHERE shop_id = ?;
            """,
            (shop_id,),
        ).fetchall()
        if not rows:
            c.close()
            return redirect(url_for("shop_view", shop_id=shop_id, msg="No offerings found to update."))

        changed = 0
        for r in rows:
            offering_id = int(r["offering_id"])
            current_status = str(r["status"] or "").strip().lower()
            raw = (request.form.get(f"status_{offering_id}") or "").strip().lower()

            if raw in ("inactive", "discontinued"):
                target_status = "discontinued"
            elif raw == "active":
                target_status = "active"
            else:
                target_status = current_status

            if target_status == current_status:
                continue

            if target_status == "active":
                set_offering_status_by_id(c, shop_id, offering_id, status="active", lock=False, commit=False)
            else:
                set_offering_status_by_id(
                    c,
                    shop_id,
                    offering_id,
                    status="discontinued",
                    lock=True,
                    commit=False,
                )
            changed += 1

        if changed > 0:
            c.commit()
            msg = f"Updated {changed} offering status{'es' if changed != 1 else ''}."
        else:
            msg = "No status changes."
        c.close()
        return redirect(url_for("shop_view", shop_id=shop_id, msg=msg))

    @app.post("/shop/<int:shop_id>/offering/<int:strain_id>/discontinue")
    def discontinue_offering(shop_id: int, strain_id: int) -> Response:
        """Manually discontinue an offering (locked)."""
        reason = request.form.get("reason", "") or "manual"
        until_utc = request.form.get("until_utc", "") or ""
        c = conn()
        set_offering_status(c, shop_id, strain_id, status="discontinued", reason=reason, until_utc=until_utc, lock=True)
        c.close()
        return redirect(url_for("shop_view", shop_id=shop_id, msg="Marked discontinued (locked)."))

    @app.post("/shop/<int:shop_id>/offering/<int:strain_id>/resume")
    def resume_offering(shop_id: int, strain_id: int) -> Response:
        """Resume an offering (unlocked)."""
        c = conn()
        set_offering_status(c, shop_id, strain_id, status="active", lock=False)
        c.close()
        return redirect(url_for("shop_view", shop_id=shop_id, msg="Resumed (unlocked)."))

    @app.get("/api/strain_suggest")
    def api_strain_suggest() -> Response:
        """Autocomplete suggestions for strain names."""
        q = (request.args.get("q", "") or "").strip()
        c = conn()
        try:
            items = strain_suggestion_items(c, q)
        finally:
            c.close()
        return jsonify(
            {
                "suggestions": [item["name_display"] for item in items],
                "items": items,
            }
        )

    return app


# -----------------------------------------------------------------------------
# Entrypoint
# -----------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Coffeeshop menu entry app.")
    ap.add_argument("--db", required=True, help="SQLite DB path (shared with scraper).")
    ap.add_argument("--shops", default=DEFAULT_SHOPS_CSV, help="Path to csd.csv for menu checks.")
    ap.add_argument("--menus-dir", default=DEFAULT_MENUS_DIR, help="Folder to store downloaded menus.")
    ap.add_argument("--scraper", default="", help="Path to scrape_update_menus.py (optional).")
    ap.add_argument(
        "--watch-dir",
        default=DEFAULT_BFWATCH_DIR,
        help="BFWatch project folder used by the in-app watch updater.",
    )
    ap.add_argument(
        "--export-json-dir",
        default="",
        help="Folder for JSON exports. Default for UI/export-only is the database folder.",
    )
    ap.add_argument(
        "--export-json-only",
        action="store_true",
        help="Export JSON and exit (do not start Flask server).",
    )
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument(
        "--no-reload",
        action="store_true",
        help="Keep running the code loaded at start-up instead of restarting when a .py file changes.",
    )
    args = ap.parse_args()

    db_path = os.path.abspath(args.db)
    app_base_dir = os.path.dirname(os.path.abspath(__file__))
    shops_csv = os.path.abspath(args.shops)
    menus_dir = os.path.abspath(args.menus_dir)
    scraper_path = os.path.abspath(args.scraper) if args.scraper else ""
    json_export_dir = os.path.abspath(args.export_json_dir) if args.export_json_dir else os.path.join(app_base_dir, DEFAULT_DATABASE_DIR)

    c = db_connect(db_path)
    db_init(c)

    # With auto-restart, this function runs in a watcher process and again in the server it
    # starts; only export once, in the server.
    in_watcher = (not args.no_reload and not args.export_json_only
                  and os.environ.get("WERKZEUG_RUN_MAIN") != "true")
    if (args.export_json_dir or args.export_json_only) and not in_watcher:
        manifest = export_json_snapshot(c, json_export_dir)
        print(f"[JSON] Exported to: {json_export_dir}")
        counts = manifest.get("counts", {})
        print(
            "[JSON] Counts:",
            f"shops={counts.get('shops', 0)}",
            f"strains={counts.get('strains', 0)}",
            f"active_offerings={counts.get('active_offerings', 0)}",
            f"menu_entries={counts.get('menu_entries', 0)}",
            f"strain_index={counts.get('strain_index', 0)}",
        )
        print(f"[PRICES] {counts.get('price_checks', 0)} prices need checking (python3 data_quality_report.py lists them)")
        print(f"[PAGES] {manifest.get('static_pages', '')}")

    c.close()

    if args.export_json_only:
        return 0

    app = create_app(
        db_path=db_path,
        shops_csv=shops_csv,
        menus_dir=menus_dir,
        scraper_path=scraper_path or None,
        json_export_dir=json_export_dir,
        watch_dir=os.path.abspath(args.watch_dir),
    )
    # Restart by itself when this file or a module it uses changes, so the admin never keeps
    # running an outdated copy (an old page builder once skipped the release list).
    app.run(host=args.host, port=args.port, debug=False,
            use_reloader=not args.no_reload, reloader_type="stat")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
