#!/usr/bin/env python3
"""Generate crawlable HTML pages for cities, coffeeshops and strains.

The interactive pages (map.html, database.html) build everything in the
browser, so search engines only see three URLs. This script reads the exported
public JSON in database/ and writes plain HTML that needs no JavaScript:

    coffeeshops/index.html                 every city with menu data
    coffeeshops/<city>/index.html          shops, prices and popular strains
    coffeeshops/<city>/<shop>/index.html   one shop's current menu
    strains/index.html                     A–Z of strains listed by 2+ shops
    strains/<strain>/index.html            prices for one strain across shops
    sitemap.xml                            all of the above plus the main pages

Every page links back into the live map and Menus & prices views. Run it after
each JSON export (the admin's Export JSON button also runs it):

    python3 build_static_pages.py

It only reads database/ and updates the three outputs above in place: pages
that did not change are left alone, and pages for shops or strains that have
left the menus are removed.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import hashlib
import math
import os
import re
import statistics
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, urlencode

SITE = "https://budfinder.org"
STYLESHEET = "/styles/budfinder-static.css?v=20261121-theme1"
# Shared with the main pages: responsive polish, the visitor's colour theme and the Settings panel.
POLISH_STYLESHEET = "/styles/budfinder-polish.css?v=20261118-review1"
THEME_SCRIPT = "/scripts/budfinder-theme.js?v=20261121-early1"
SETTINGS_SCRIPT = "/scripts/budfinder-page-settings.js?v=20261121-links1"
SOCIAL_IMAGE = f"{SITE}/static/images/budfinder-social.png"
MIN_STRAIN_SHOPS = 2  # single-shop strains stay in the live explorer only
# Menu words that are a kind of weed rather than a strain. Their pages stay on the site but are kept
# out of search engines, so "Cali price in the Netherlands" from a couple of listings doesn't
# pass for the Cali price (Cali is priced apart everywhere else).
NOINDEX_STRAINS = {"cali"}
UNAVAILABLE_STATUSES = {"closed", "archived", "archive", "previous", "old", "error", "failed"}
TRUSTED_DATE_FIELDS = (
    "source_menu_date", "menu_date", "listing_date", "menu_changed_at_utc", "checked_at",
    "checked_at_utc", "source_checked_at", "source_updated_at", "source_seen_at",
    "scraped_at", "scraped_at_utc", "fetched_at_utc", "created_at",
)
TYPE_ORDER = ["sativa", "indica", "hybrid", "hash"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
HOURS_SCRIPT = "/scripts/budfinder-hours.js?v=20261121-hours1"
LEGAL_TITLE = "Grown under the Dutch regulated cannabis trial"
GENERATED_DIRS = ("coffeeshops", "strains")
CHECK_NOTE = '<small class="warn" title="This looks like a menu typo, so it is left out of typical and lowest prices.">Check price</small>'
OLD_NOTE = '<small class="warn" title="This menu is over a year old, so its prices are left out of typical and lowest prices.">Old menu</small>'
HOURS_FILE = "opening_hours.json"  # written once by scripts/fetch_opening_hours.py
SHOP_PAGES_FILE = "shop_pages.json"  # written here: shop and city page paths for the interactive pages
MARKER_FILE = ".generated-by-build_static_pages"
IMAGE_SUFFIXES = {".png", ".webp", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".avif"}


# ---------------------------------------------------------------- helpers

def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def slugify(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    text = text.lower().replace("&", " and ").replace("'", "")
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "item"


def unique_slug(base: str, taken: set) -> str:
    slug, n = base, 2
    while slug in taken:
        slug = f"{base}-{n}"
        n += 1
    taken.add(slug)
    return slug


def display_city(name: str) -> str:
    name = str(name or "").strip()
    return name[:1].upper() + name[1:] if name else ""


# ALL-CAPS menu names are softened for display; these stay in capitals. Keep in step with budfinder-data.js.
CAPS_KEEP = {"OG", "AK", "LA", "LC", "PH", "NL", "RS", "BX", "FW", "UK", "USA", "XXL", "BCN", "THC", "CBD",
             "GSC", "SFV", "GMO", "MAC", "AMG", "OGKB", "LSD"}
CAPS_WORDS = {"UP", "OF", "IN", "ON", "MY", "TO", "NO", "GO", "DO", "BY", "IS", "IT", "OR", "AN", "AT", "THE",
              "AND", "ICE", "BOX", "RED", "TOP", "PIE", "GUM", "POP", "DOG", "SUN", "SKY", "HOT", "BIG", "OLD",
              "NEW", "MAD"}


def _soften_caps(word: str) -> str:
    if word == "X":
        return "x"  # a cross, as in "Gelato x Runtz"
    out = []
    for part in re.split(r"([-/])", word):
        if not re.search(r"[A-Z]", part) or part in CAPS_KEEP:
            out.append(part)
        elif re.search(r"\d", part):
            # G13, AK47 and S5 stay; 2FACE becomes 2Face.
            match = re.fullmatch(r"(\d+)([A-Z]{4,})", part)
            out.append(match.group(1) + match.group(2).capitalize() if match else part)
        elif not re.search(r"[AEIOUY]", part) or (len(part) <= 3 and part not in CAPS_WORDS):
            out.append(part)  # RBZL, AMG: initials
        else:
            out.append(part.capitalize())
    return "".join(out)


def display_strain(name: str) -> str:
    """Title-case lower-case names, soften ALL-CAPS ones, leave deliberate mixed capitals alone."""
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if name and name == name.lower():
        return " ".join(part[:1].upper() + part[1:] for part in name.split(" "))
    if name == name.upper() and re.search(r"[A-Z]{4,}", name):
        return " ".join(_soften_caps(word) for word in name.split(" "))
    return name


def hours_week(entry: Dict[str, Any]) -> Optional[List[str]]:
    """Seven opening-hours strings, Monday first, or None if the week is incomplete."""
    by_day = {str(day.get("day") or "").lower(): str(day.get("hours") or "").strip()
              for day in entry.get("days") or [] if isinstance(day, dict)}
    week = [by_day.get(day.lower(), "") for day in DAYS]
    valid = all(re.fullmatch(r"\d{1,2}:\d{2}\s*[–—-]\s*\d{1,2}:\d{2}", h) or h.lower() == "closed" for h in week)
    return week if valid else None


def hours_summary(week: List[str]) -> List[Tuple[str, str]]:
    """[("Daily", "10:00–00:00")] or [("Mon–Wed", …), ("Thu–Sat", …)]. Keep in step with budfinder-hours.js."""
    tidy = ["Closed" if h.lower() == "closed" else re.sub(r"\s*[–—-]\s*", "–", h) for h in week]
    groups: List[List[Any]] = []
    for index, hours in enumerate(tidy):
        if groups and groups[-1][2] == hours:
            groups[-1][1] = index
        else:
            groups.append([index, index, hours])
    if len(groups) == 1:
        return [("Daily", groups[0][2])]
    if len(groups) > 2 and groups[0][2] == groups[-1][2]:
        tail = groups.pop()
        groups[0][0] = tail[0]  # "Sun–Wed" reads better than "Mon–Wed … Sun"
        if groups[0][2] == "Closed":
            groups.append(groups.pop(0))
    short = [day[:3] for day in DAYS]
    return [(short[a] if a == b else f"{short[a]}–{short[b]}", hours) for a, b, hours in groups]


def money(value: Optional[float]) -> str:
    if value is None:
        return "–"
    rounded = round(float(value) + 1e-9, 2)
    return f"€{rounded:.0f}" if rounded == int(rounded) else f"€{rounded:.2f}"


def per_gram(value: Optional[float]) -> str:
    return f"{money(value)}/g" if value is not None else "–"


def parse_time(value: Any) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            moment = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def listing_date(row: Dict[str, Any], now: datetime) -> Optional[datetime]:
    """Same precedence as the explorer: bulk refresh times never count as a menu date."""
    for field in TRUSTED_DATE_FIELDS:
        moment = parse_time(row.get(field))
        if moment:
            return moment if moment <= now else None
    return None


def fmt_date(moment: Optional[datetime]) -> str:
    return f"{moment.day} {moment.strftime('%b %Y')}" if moment else "Unknown"


def fmt_long_date(moment: Optional[datetime]) -> str:
    return f"{moment.day} {moment.strftime('%B %Y')}" if moment else "Unknown"


def clean_address(value: Any, name: str = "") -> str:
    """An address line without the shop name some sources put in front."""
    text = " ".join(str(value or "").split())
    if name and text.lower().startswith(name.strip().lower() + ","):
        text = text[len(name.strip()) + 1:].strip()
    return text


def median(values: Iterable[float]) -> Optional[float]:
    items = [v for v in values if v is not None]
    return statistics.median(items) if items else None


def pack_label(row: Dict[str, Any]) -> str:
    try:
        price = float(row.get("package_price_amount"))
        weight = float(row.get("package_weight_g"))
    except (TypeError, ValueError):
        return ""
    if price <= 0 or weight <= 0 or weight == 1:
        return ""
    weight_text = f"{weight:g}g"
    return f"{money(price)} / {weight_text}"


def gram_price(row: Dict[str, Any]) -> Optional[float]:
    if str(row.get("price_currency") or "€") != "€":
        return None
    if str(row.get("price_unit") or "g").strip().lower() not in {"g", "gram", ""}:
        return None
    try:
        value = float(row.get("price_amount"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


# ---------------------------------------------------------------- data

def _source_token(value: Any) -> str:
    from urllib.parse import unquote
    decoded = unquote(str(value or "")).lower().removeprefix("cs-").replace("&", "and")
    return re.sub(r"[^a-z0-9]+", "", decoded)


def _menu_file_token(image_url: Any) -> str:
    """The menu image's own file name, leaving out its folder: a successor's menus can sit
    in the old shop's folder (Tyson 2.0's are under Softland/). Mirrors _home_menu_file_token."""
    path = str(image_url or "").split("?", 1)[0].split("#", 1)[0]
    return _source_token(path.rsplit("/", 1)[-1])


def unavailable_shop_ids(shops: List[Dict[str, Any]]) -> set:
    """Mirror coffeeshop_menu_app._home_unavailable_shop_ids so page counts match the homepage.

    Kept as a copy because the admin module needs Flask to import.
    """
    def own_tokens(shop: Dict[str, Any]) -> set:
        return {
            token for token in (
                _source_token(shop.get("name")),
                _source_token(str(shop.get("shop_key") or "").removeprefix("cs-")),
            ) if len(token) >= 5
        }

    closed_tokens = set().union(*(own_tokens(s) for s in shops if int(s.get("is_closed") or 0) == 1)) if shops else set()

    def source_conflicts(shop: Dict[str, Any]) -> bool:
        source = _menu_file_token(shop.get("image_url"))
        if not source:
            return False
        mine = own_tokens(shop)
        return any(token not in mine and token in source for token in closed_tokens)

    return {
        str(shop.get("shop_id") or "")
        for shop in shops
        if int(shop.get("is_closed") or 0) == 1
        or int(shop.get("show_in_admin") or 0) == 0
        or str(shop.get("menu_status") or "").strip().lower() in UNAVAILABLE_STATUSES
        or source_conflicts(shop)
    }


class Dataset:
    def __init__(self, root: Path):
        db = root / "database"
        self.root = root
        self.now = datetime.now(timezone.utc)
        self.summary = json.loads((db / "home_summary.json").read_text(encoding="utf-8"))
        self.exported = parse_time(self.summary.get("exported_at_utc")) or self.now
        shops = json.loads((db / "shops.json").read_text(encoding="utf-8"))
        offerings = json.loads((db / "active_offerings.json").read_text(encoding="utf-8"))
        catalogue = {}
        catalogue_path = db / "locations" / "coffeeshops.csv"
        if catalogue_path.exists():
            with catalogue_path.open(encoding="utf-8-sig", newline="") as handle:
                catalogue = {row.get("shop_key", ""): row for row in csv.DictReader(handle)}

        unavailable = unavailable_shop_ids(shops) | {
            str(shop.get("shop_id"))
            for shop in shops
            if str((catalogue.get(shop.get("shop_key")) or {}).get("status") or "open").strip().lower() in {"closed", "permanently closed"}
        }
        self.shop_meta = {str(shop.get("shop_id")): shop for shop in shops}
        self.catalogue = catalogue
        hours_path = db / HOURS_FILE
        self.hours = json.loads(hours_path.read_text(encoding="utf-8")) if hours_path.exists() else {}

        self.rows: List[Dict[str, Any]] = []
        for row in offerings:
            if str(row.get("shop_id")) in unavailable:
                continue
            price = gram_price(row)
            item = dict(row)
            item["_price"] = price
            # Likely typos (price_checks.py) are shown but never compared.
            item["_checked"] = bool(str(row.get("price_check") or "").strip())
            # So are listings from menus over a year old (the export sets old_menu).
            item["_old"] = int(row.get("old_menu") or 0) == 1
            # Cali imports cost about twice as much, so they are compared with other Cali listings only.
            item["_cali"] = int(row.get("is_cali") or 0) == 1
            item["_cmp"] = None if item["_checked"] or item["_old"] else price
            item["_date"] = listing_date(row, self.now)
            item["_strain_key"] = re.sub(r"\s+", " ", str(row.get("strain_name_normalised") or row.get("strain_name") or "").strip().lower())
            if item["_strain_key"]:
                self.rows.append(item)

        self._build_shops()
        self._build_strains()
        self._build_cities()
        regular = [r["_cmp"] for r in self.rows if r["_cmp"] is not None and not r["_cali"]]
        cali = [r["_cmp"] for r in self.rows if r["_cmp"] is not None and r["_cali"]]
        self.national = median(regular or [r["_cmp"] for r in self.rows if r["_cmp"] is not None])
        self.national_cali = median(cali) if regular and cali else None

    def _build_shops(self) -> None:
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in self.rows:
            grouped[str(row.get("shop_id"))].append(row)
        city_taken: Dict[str, set] = defaultdict(set)
        self.shops: Dict[str, Dict[str, Any]] = {}
        for shop_id, rows in sorted(grouped.items(), key=lambda item: str(item[1][0].get("shop_name") or "").lower()):
            first = rows[0]
            meta = self.shop_meta.get(shop_id, {})
            shop_key = str(first.get("shop_key") or meta.get("shop_key") or "")
            cat = self.catalogue.get(shop_key, {})
            city = display_city(first.get("shop_city") or meta.get("city") or cat.get("city") or "")
            city_slug = slugify(cat.get("city_slug") or city)
            name = str(first.get("shop_name") or meta.get("name") or "Coffeeshop").strip()
            prices = [r["_cmp"] for r in rows if r["_cmp"] is not None]
            own_prices = [r["_price"] for r in rows if r["_price"] is not None and not r["_checked"]]
            dates = [r["_date"] for r in rows if r["_date"]]
            address = clean_address(meta.get("address"), name) or " ".join(
                part for part in (cat.get("address"), cat.get("postcode")) if part).strip()
            self.shops[shop_id] = {
                "id": shop_id,
                "key": shop_key,
                "name": name,
                "city": city,
                "city_slug": city_slug,
                "slug": unique_slug(slugify(name), city_taken[city_slug]),
                "rows": rows,
                "strain_count": len({r["_strain_key"] for r in rows}),
                "median": median(prices),
                "low": min(prices) if prices else None,
                # The shop's own figures, shown on its page even for an old menu.
                "own_median": median(own_prices),
                "own_low": min(own_prices) if own_prices else None,
                "old_menu": any(r["_old"] for r in rows),
                "dated": bool(parse_time(meta.get("source_menu_date"))),
                "latest": max(dates) if dates else None,
                "address": address,
                "lat": cat.get("lat"),
                "lng": cat.get("lng"),
                "logo": self._logo_src(str(cat.get("logo") or "").strip()),
                "source_url": str(meta.get("shop_url") or cat.get("website") or "").strip(),
            }
        for shop in self.shops.values():
            shop["path"] = f"/coffeeshops/{shop['city_slug']}/{shop['slug']}/"

    def _logo_src(self, logo: str) -> str:
        """Prefer the small WebP copy; skip logos whose files are missing."""
        if not logo:
            return ""
        stem = re.sub(r"\.[a-z0-9]+$", "", logo, flags=re.I)
        if (self.root / "images" / "logos" / "thumbs" / f"{stem}.webp").exists():
            return f"/images/logos/thumbs/{quote(stem)}.webp"
        if (self.root / "images" / "logos" / logo).exists():
            return f"/images/logos/{quote(logo)}"
        return ""

    def _build_strains(self) -> None:
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for row in self.rows:
            grouped[row["_strain_key"]].append(row)
        taken: set = {"index"}
        self.strains: Dict[str, Dict[str, Any]] = {}
        for key, rows in sorted(grouped.items()):
            shop_ids = {str(r.get("shop_id")) for r in rows}
            names = Counter(str(r.get("strain_name") or "").strip() for r in rows if r.get("strain_name"))
            name = display_strain(names.most_common(1)[0][0] if names else key)
            prices = [r["_cmp"] for r in rows if r["_cmp"] is not None]
            regular = [r["_cmp"] for r in rows if r["_cmp"] is not None and not r["_cali"]]
            cali = [r["_cmp"] for r in rows if r["_cmp"] is not None and r["_cali"]]
            types = Counter(str(r.get("base_type") or "").lower() for r in rows if r.get("base_type"))
            strain = {
                "key": key,
                "name": name,
                "rows": rows,
                "shop_ids": shop_ids,
                "median": median(regular or prices),
                "cali_median": median(cali) if regular and cali else None,
                "group_median": {False: median(regular), True: median(cali)},
                "group_shops": {flag: len({str(r.get("shop_id")) for r in rows if r["_cmp"] is not None and r["_cali"] == flag})
                                for flag in (False, True)},
                "low": min(prices) if prices else None,
                "high": max(prices) if prices else None,
                "type": types.most_common(1)[0][0] if types else "",
                "cities": sorted({self.shops[s]["city"] for s in shop_ids if s in self.shops}),
                "published": len(shop_ids) >= MIN_STRAIN_SHOPS and bool(prices),
                "indexed": slugify(name) not in NOINDEX_STRAINS,
            }
            if strain["published"]:
                strain["slug"] = unique_slug(slugify(name), taken)
                strain["path"] = f"/strains/{strain['slug']}/"
            self.strains[key] = strain

    def _build_cities(self) -> None:
        grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for shop in self.shops.values():
            grouped[shop["city_slug"]].append(shop)
        self.cities: Dict[str, Dict[str, Any]] = {}
        for slug, shops in grouped.items():
            rows = [row for shop in shops for row in shop["rows"]]
            prices = [r["_cmp"] for r in rows if r["_cmp"] is not None]
            regular = [r["_cmp"] for r in rows if r["_cmp"] is not None and not r["_cali"]]
            cali = [r["_cmp"] for r in rows if r["_cmp"] is not None and r["_cali"]]
            strain_shops: Dict[str, set] = defaultdict(set)
            for row in rows:
                strain_shops[row["_strain_key"]].add(str(row.get("shop_id")))
            self.cities[slug] = {
                "slug": slug,
                "name": shops[0]["city"],
                "path": f"/coffeeshops/{slug}/",
                "shops": sorted(shops, key=lambda s: s["name"].lower()),
                "listing_count": len(rows),
                "strain_count": len(strain_shops),
                "median": median(regular or prices),
                "cali_median": median(cali) if regular and cali else None,
                "low": min(prices) if prices else None,
                "top_strains": sorted(strain_shops.items(), key=lambda item: (-len(item[1]), item[0]))[:12],
            }

    def strain_link(self, key: str, label: Optional[str] = None) -> str:
        strain = self.strains.get(key)
        text = esc(label or (strain["name"] if strain else key))
        if strain and strain.get("published"):
            return f'<a href="{strain["path"]}">{text}</a>'
        return text


# ---------------------------------------------------------------- layout

def live_url(page: str, **params: str) -> str:
    query = urlencode({k: v for k, v in params.items() if v})
    return f"/{page}" + (f"?{query}" if query else "")


def logo_html(shop: Dict[str, Any], size: int = 48) -> str:
    src = shop.get("logo") or ""
    if src:
        return f'<img class="logo" src="{src}" width="{size}" height="{size}" alt="" loading="lazy" decoding="async">'
    initials = "".join(part[:1] for part in shop["name"].split()[:2]).upper() or "CS"
    return f'<span class="logo logo-initials" aria-hidden="true">{esc(initials)}</span>'


# The same floating navigation and brand as the homepage, map and Menus & prices.
SITE_NAV = """  <nav class="app-mode-toggle" aria-label="Main navigation">
    <a href="/">Home</a><a href="/map.html">Map</a><a href="/database.html">Menus &amp; prices</a><a href="#settings" data-budfinder-settings-toggle>Settings</a>
  </nav>"""
BRAND_LOCKUP = ('<a class="brand budfinder-brand-lockup" href="/" aria-label="Budfinder home">'
                '<span class="budfinder-brand-mark" aria-hidden="true"></span>'
                '<span class="budfinder-brand-name">Budfinder</span></a>')


def page(*, path: str, title: str, description: str, crumbs: List[Tuple[str, str]],
         body: str, dataset: Dataset, extra_ld: Optional[Dict[str, Any]] = None, hours: bool = False,
         indexed: bool = True) -> str:
    breadcrumb = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {"@type": "ListItem", "position": i + 1, "name": name, "item": f"{SITE}{href}"}
            for i, (name, href) in enumerate(crumbs)
        ],
    }
    ld = [breadcrumb] + ([extra_ld] if extra_ld else [])
    crumb_html = " <span aria-hidden=\"true\">›</span> ".join(
        f'<a href="{href}">{esc(name)}</a>' if i < len(crumbs) - 1 else f'<span aria-current="page">{esc(name)}</span>'
        for i, (name, href) in enumerate(crumbs)
    )
    # Pages carry no export date, so a page only changes (and needs uploading) when its own content does.
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}" />
  {f'<link rel="canonical" href="{SITE}{path}" />' if indexed else '<meta name="robots" content="noindex, follow" />'}
  <meta property="og:title" content="{esc(title)}" />
  <meta property="og:description" content="{esc(description)}" />
  <meta property="og:type" content="website" />
  <meta property="og:url" content="{SITE}{path}" />
  <meta property="og:image" content="{SOCIAL_IMAGE}" />
  <meta name="twitter:card" content="summary_large_image" />
  <link rel="icon" type="image/x-icon" href="/images/budfinder-badge-v3.ico" />
  <link rel="stylesheet" href="{POLISH_STYLESHEET}" />
  <link rel="stylesheet" href="{STYLESHEET}" />
  <script src="{THEME_SCRIPT}"></script>
  <script src="{SETTINGS_SCRIPT}" defer></script>
  <script type="application/ld+json">{json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")}</script>{f"""
  <script src="{HOURS_SCRIPT}" defer></script>""" if hours else ""}
</head>
<body>
  <a class="skip-link" href="#content">Skip to content</a>
{SITE_NAV}
  <main id="content">
    {BRAND_LOCKUP}
    <nav class="crumbs" aria-label="Breadcrumb">{crumb_html}</nav>
{body}
  </main>
  <footer class="site-footer">
    <p>Prices come from published coffeeshop menus and can change. Stock changes and shops may have unlisted items.</p>
    <p>For adults 18+. Follow local laws and coffeeshop rules. <a href="/coffeeshops/">All cities</a> · <a href="/strains/">All strains</a></p>
  </footer>
</body>
</html>
"""


def listing_tags(row: Dict[str, Any]) -> str:
    """Cali and legal-trial chips, then the grower."""
    chips = []
    if row.get("_cali"):
        chips.append('<span class="chip chip-cali">Cali</span>')
    if int(row.get("is_legal") or 0) == 1:
        chips.append(f'<span class="chip chip-legal" title="{LEGAL_TITLE}">Legal project</span>')
    grower = f'<small>Grower: {esc(row["grower"])}</small>' if row.get("grower") else ""
    return "".join(chips) + grower


def hours_attr(ds: Dataset, shop: Dict[str, Any]) -> str:
    """The shop's week as a data-hours attribute value, for scripts/budfinder-hours.js."""
    week = hours_week((ds.hours.get("shops") or {}).get(str(shop["id"])) or {})
    return esc(json.dumps(week, ensure_ascii=False, separators=(",", ":"))) if week else ""


KPI_ICONS = {
    "shops": "/images/key-figures/shopfront.png",
    "listings": "/images/key-figures/menu-card.png",
    "strains": "/images/key-figures/leaf.png",
    "price": "/images/key-figures/euro-price-tag.png",
    "low": "/images/key-figures/coin-purse.png",
    "high": "/images/key-figures/jewellers-scale.png",
}
HOURS_ICON = "/images/key-figures/pocket-watch.png"


def kpi(label: str, value: str, note: str = "", icon: str = "", feature: bool = False) -> str:
    """A key-figure tile, as on the homepage dashboard."""
    img = (f'<img class="kpi-icon" src="{KPI_ICONS[icon]}" alt="" width="160" height="160" loading="lazy" decoding="async">'
           if icon else "")
    return (f'<div class="kpi{" is-feature" if feature else ""}">{img}<span class="kpi-label">{esc(label)}</span>'
            f'<strong class="kpi-value">{esc(value)}</strong>{f"<small>{esc(note)}</small>" if note else ""}</div>')


def price_band(amount: Optional[float], reference: Optional[float]) -> str:
    """below, about (within 4%) or above a reference price."""
    if not reference or amount is None:
        return ""
    if amount < reference * 0.96:
        return "below"
    if amount > reference * 1.04:
        return "above"
    return "about"


BAND_WORDS = {"below": "below", "about": "about the same as", "above": "above"}


def bars(rows: List[Dict[str, Any]], reference: Optional[float] = None, reference_name: str = "") -> str:
    """Ranked bars that start at zero. Every value is also written as text; the bar only shows size."""
    if not rows:
        return ""
    top = max([r["amount"] for r in rows if r.get("amount")] + ([reference] if reference else []) or [1])
    ref = f' style="--ref:{reference / top:.4f}"' if reference else ""
    items = []
    for r in rows:
        band = r.get("band", "")
        dot = f'<span class="bar-dot is-{band}" aria-hidden="true"></span>' if band else ""
        words = f'<span class="sr-only">, {BAND_WORDS[band]} {esc(reference_name)}</span>' if band and reference_name else ""
        share = (r.get("amount") or 0) / top
        items.append(
            f'<li><a class="bar-link" href="{esc(r["href"])}">'
            f'<span class="bar-name">{dot}{esc(r["name"])}</span>'
            f'<span class="bar-track{" has-ref" if reference else ""}"{ref} aria-hidden="true">'
            f'<span class="bar-fill" style="--share:{share:.4f}"></span></span>'
            f'<strong class="bar-value">{esc(r["value"])}</strong>'
            f'<small class="bar-meta">{esc(r.get("meta", ""))}{words}</small></a></li>')
    return f'<ol class="bars">{"".join(items)}</ol>'


def map_xy(lat: float, lng: float) -> Tuple[float, float]:
    """images/netherlands-engraved.svg is Web Mercator; this is the transform in its metadata."""
    x = -861.564073547205 + 277.128380573864 * lng
    y = 17707.753556607862 - 277.128380573864 * math.degrees(math.asinh(math.tan(math.radians(lat))))
    return x, y


MAP_LEGEND = ('<figcaption class="nlmap-legend"><span><span class="bar-dot is-below"></span>Below {ref}</span>'
              '<span><span class="bar-dot is-about"></span>About the same</span>'
              '<span><span class="bar-dot is-above"></span>Above</span><span>Bigger dot: more shops</span></figcaption>')


def nl_map(dots: List[Dict[str, Any]], legend: str = "", css: str = "") -> str:
    """The engraved Netherlands with a dot per city. It repeats the list beside it, so it is hidden from screen readers."""
    circles = []
    for d in sorted(dots, key=lambda d: -d["size"]):
        x, y = map_xy(d["lat"], d["lng"])
        r = 20 + 34 * math.sqrt(max(0.0, min(1.0, d["size"])))
        circles.append(
            f'<a href="{esc(d["href"])}" tabindex="-1"><circle class="nl-halo" cx="{x:.1f}" cy="{y:.1f}" r="{r + 6:.1f}"/>'
            f'<circle class="nl-dot is-{d["band"]}" cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}"><title>{esc(d["label"])}</title></circle></a>')
    return (f'<figure class="nlmap{(" " + css) if css else ""}" aria-hidden="true"><div class="nlmap-frame">'
            '<img src="/images/netherlands-engraved.svg" alt="" width="1200" height="1400" loading="lazy" decoding="async">'
            '<svg class="nlmap-dots" viewBox="0 0 1200 1400" focusable="false"><defs>'
            '<pattern id="nl-hatch" width="10" height="10" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">'
            '<rect width="10" height="10" fill="#c2551d"/><line x1="0" y1="0" x2="0" y2="10" stroke="#f6efd6" stroke-width="3"/>'
            f'</pattern></defs>{"".join(circles)}</svg></div>{legend}</figure>')


def stat(label: str, value: str, note: str = "") -> str:
    return f'<div class="stat"><span>{esc(label)}</span><strong>{esc(value)}</strong>{f"<small>{esc(note)}</small>" if note else ""}</div>'


def plural(count: int, word: str, many: Optional[str] = None) -> str:
    return f"{count:,} {word if count == 1 else (many or word + 's')}"


# ---------------------------------------------------------------- pages

def strain_page(ds: Dataset, strain: Dict[str, Any]) -> str:
    rows = sorted(strain["rows"], key=lambda r: (r["_cmp"] if r["_cmp"] is not None else 1e9,
                                                ds.shops[str(r["shop_id"])]["name"].lower()))
    shop_count = len(strain["shop_ids"])
    by_city: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        shop = ds.shops[str(row["shop_id"])]
        by_city[shop["city_slug"]].append(row)
    city_bars, city_dots = [], []
    most_here = max([len({str(r["shop_id"]) for r in items}) for items in by_city.values()] or [1])
    for slug, items in by_city.items():
        city = ds.cities[slug]
        prices = ([r["_cmp"] for r in items if r["_cmp"] is not None and not r["_cali"]]
                  or [r["_cmp"] for r in items if r["_cmp"] is not None])
        typical = median(prices)
        shops_here = len({str(r["shop_id"]) for r in items})
        band = price_band(typical, strain["median"])
        if typical is not None:
            city_bars.append({"name": city["name"], "href": city["path"], "amount": typical, "value": per_gram(typical),
                              "meta": f'{plural(shops_here, "shop")} · from {per_gram(min(prices))}', "band": band})
        point = city_point(city)
        if point and typical is not None:
            city_dots.append({"lat": point[0], "lng": point[1], "size": shops_here / most_here, "band": band or "about",
                              "href": city["path"], "label": f'{city["name"]}: typical {per_gram(typical)}, {plural(shops_here, "shop")}'})
    city_bars.sort(key=lambda r: (r["amount"], r["name"].lower()))
    listing_rows = []
    for row in rows:
        shop = ds.shops[str(row["shop_id"])]
        listing_rows.append(
            f'<tr><td><a href="{shop["path"]}">{esc(shop["name"])}</a>{listing_tags(row)}</td>'
            f'<td><a href="{ds.cities[shop["city_slug"]]["path"]}">{esc(shop["city"])}</a></td>'
            f'<td class="num"><strong>{per_gram(row["_price"])}</strong>{f"<small>{esc(pack_label(row))}</small>" if pack_label(row) else ""}{CHECK_NOTE if row["_checked"] else OLD_NOTE if row["_old"] else ""}</td>'
            f'<td class="num">{esc(fmt_date(row["_date"]))}</td></tr>'
        )
    type_chip = f'<span class="chip type-{esc(strain["type"])}">{esc(strain["type"])}</span>' if strain["type"] else ""
    cities_text = ", ".join(strain["cities"][:4]) + (" and more" if len(strain["cities"]) > 4 else "")
    body = f"""
    <header class="hero">
      <p class="eyebrow">Strain prices {type_chip}</p>
      <h1>{esc(strain["name"])}</h1>
      <p class="lead">Listed by {plural(shop_count, "coffeeshop")} in {plural(len(strain["cities"]), "city", "cities")}. Typical price {per_gram(strain["median"])}, from {per_gram(strain["low"])}.</p>
      <div class="kpis">
        {kpi("Typical price", per_gram(strain["median"]), f'Median listing · Cali {per_gram(strain["cali_median"])}' if strain["cali_median"] else "Median listing", "price", True)}
        {kpi("Lowest", per_gram(strain["low"]), "Cheapest compared listing", "low")}
        {kpi("Highest", per_gram(strain["high"]), "Priciest compared listing", "high")}
        {kpi("Coffeeshops", f"{shop_count:,}", f'in {plural(len(strain["cities"]), "city", "cities")}', "shops")}
      </div>
      <div class="actions">
        <a class="button primary" href="{esc(live_url("database.html", explore="1", detail="strain", strain=strain["name"]))}">Compare with filters</a>
        <a class="button" href="{esc(live_url("map.html", search=strain["name"], source="static"))}">Show on map</a>
      </div>
    </header>
    <section class="panel">
      <p class="eyebrow">Prices around the Netherlands</p>
      <h2>{esc(strain["name"])} prices by city</h2>
      <p class="muted">Typical listed price per gram in each city, cheapest first. The line marks the typical price across the Netherlands, {per_gram(strain["median"])}.</p>
      <div class="map-split">
        {nl_map(city_dots, MAP_LEGEND.format(ref="the typical price")) if city_dots else ""}
        {bars(city_bars, strain["median"], "the typical price")}
      </div>
    </section>
    <section>
      <h2>Listed prices and shops</h2>
      <p class="muted">Lowest listed price first. Dates describe source menus or observations. Check with the shop before travelling for a specific item.</p>
      <div class="table-wrap"><table>
        <thead><tr><th scope="col">Coffeeshop</th><th scope="col">City</th><th scope="col" class="num">Price</th><th scope="col" class="num">Menu date</th></tr></thead>
        <tbody>{"".join(listing_rows)}</tbody>
      </table></div>
    </section>"""
    return page(
        path=strain["path"],
        title=f"{strain['name']} price in the Netherlands – {shop_count} coffeeshops | Budfinder",
        description=(f"{strain['name']} is on the menu at {shop_count} Dutch coffeeshops in {cities_text}. "
                     f"Typical price {per_gram(strain['median'])}, from {per_gram(strain['low'])}."),
        crumbs=[("Home", "/"), ("Strains", "/strains/"), (strain["name"], strain["path"])],
        body=body, dataset=ds, indexed=strain["indexed"],
    )


def shop_page(ds: Dataset, shop: Dict[str, Any]) -> str:
    city = ds.cities[shop["city_slug"]]
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in shop["rows"]:
        groups[str(row.get("base_type") or "other").lower()].append(row)
    ordered = sorted(groups.items(), key=lambda item: (TYPE_ORDER.index(item[0]) if item[0] in TYPE_ORDER else 9, item[0]))
    sections = []
    for kind, rows in ordered:
        rows.sort(key=lambda r: str(r.get("strain_name") or "").lower())
        trs = []
        for row in rows:
            strain = ds.strains.get(row["_strain_key"]) or {}
            # Compared with the same strain elsewhere, Cali with Cali.
            typical = (strain.get("group_median") or {}).get(row["_cali"])
            compare = ""
            if row["_checked"]:
                compare = CHECK_NOTE
            elif typical and row["_cmp"] is not None and (strain.get("group_shops") or {}).get(row["_cali"], 0) >= 2:
                diff = (row["_cmp"] - typical) / typical
                if diff <= -0.1:
                    compare = '<small class="good">Below typical</small>'
                elif diff >= 0.1:
                    compare = '<small class="warn">Above typical</small>'
            trs.append(
                f'<tr><td>{ds.strain_link(row["_strain_key"], display_strain(row.get("strain_name")))}{listing_tags(row)}</td>'
                f'<td class="num"><strong>{per_gram(row["_price"])}</strong>{f"<small>{esc(pack_label(row))}</small>" if pack_label(row) else ""}{compare}</td></tr>'
            )
        label = kind.capitalize()
        sections.append(f"""
    <section>
      <h2>{esc(label)} <span class="count">{len(rows)}</span></h2>
      <div class="table-wrap"><table>
        <thead><tr><th scope="col">Strain</th><th scope="col" class="num">Price</th></tr></thead>
        <tbody>{"".join(trs)}</tbody>
      </table></div>
    </section>""")
    source = (f'<a class="button" href="{esc(shop["source_url"])}" rel="nofollow noopener" target="_blank">View source menu</a>'
              if shop["source_url"] else "")
    address = f'<p class="muted">{esc(shop["address"])}</p>' if shop["address"] else ""
    date_words = "Menu dated" if shop["dated"] else "Menu last changed"
    old_notice = (f'<p class="notice">This menu is from {esc(fmt_long_date(shop["latest"]))}. It is over a year old, '
                  "so its prices are left out of typical and lowest prices on Budfinder.</p>"
                  if shop["old_menu"] else "")
    body = f"""
    <header class="hero hero-shop">
      <div class="identity">{logo_html(shop, 64)}<div>
        <p class="eyebrow">Coffeeshop in <a href="{city["path"]}">{esc(shop["city"])}</a></p>
        <h1>{esc(shop["name"])}</h1>
      </div></div>
      {address}{f"""
      <p class="open-status" data-hours="{hours_attr(ds, shop)}" hidden></p>""" if hours_attr(ds, shop) else ""}
      <p class="lead">{plural(shop["strain_count"], "strain")} on the menu, from {per_gram(shop["own_low"])}. {date_words} {esc(fmt_long_date(shop["latest"]))}.</p>
      <div class="actions">{source}</div>
      {old_notice}
      <div class="kpis">
        {kpi("Typical price", per_gram(shop["own_median"]), "Median listing on this menu", "price", True)}
        {kpi("Cheapest", per_gram(shop["own_low"]), "Lowest listed price", "low")}
        {kpi("Menu items", f"{len(shop['rows']):,}", plural(shop["strain_count"], "strain"), "listings")}
        {kpi("City typical", per_gram(city["median"]), f'{city["name"]} · Cali {per_gram(city["cali_median"])}' if city["cali_median"] else city["name"], "shops")}
      </div>
      <div class="actions">
        <a class="button primary" href="{esc(live_url("map.html", shops=shop["id"], city=shop["city"], source="static"))}">Open on map</a>
        <a class="button" href="{esc(live_url("database.html", explore="1", detail="shop", shop_id=shop["id"]))}">Full menu tools</a>
      </div>
      <p class="muted">Travelling for a specific item? Check with the shop first.</p>
    </header>{hours_section(ds, shop)}{"".join(sections)}"""
    extra = None
    if shop.get("lat") and shop.get("lng"):
        extra = {
            "@context": "https://schema.org",
            "@type": "Place",
            "name": shop["name"],
            "address": {"@type": "PostalAddress", "addressLocality": shop["city"], "addressCountry": "NL",
                        **({"streetAddress": shop["address"]} if shop["address"] else {})},
            "geo": {"@type": "GeoCoordinates", "latitude": shop["lat"], "longitude": shop["lng"]},
        }
    return page(
        path=shop["path"],
        title=f"{shop['name']}, {shop['city']} – menu and prices | Budfinder",
        description=(f"{shop['name']} coffeeshop in {shop['city']}: {plural(shop['strain_count'], 'strain')} on the menu, "
                     f"from {per_gram(shop['own_low'])}, typical {per_gram(shop['own_median'])}. {date_words} {fmt_long_date(shop['latest'])}."),
        crumbs=[("Home", "/"), ("Coffeeshops", "/coffeeshops/"), (shop["city"], city["path"]), (shop["name"], shop["path"])],
        body=body, dataset=ds, extra_ld=extra, hours=bool(hours_attr(ds, shop)),
    )


def hours_section(ds: Dataset, shop: Dict[str, Any]) -> str:
    """Opening hours from the one-off coffeeshopdirect.com fetch, if we have them."""
    entry = (ds.hours.get("shops") or {}).get(str(shop["id"])) or {}
    days = [day for day in entry.get("days") or [] if day.get("day") and day.get("hours")]
    if not days and not entry.get("summary"):
        return ""
    checked = fmt_long_date(parse_time(entry.get("checked_at_utc") or ds.hours.get("fetched_at_utc")))
    week = hours_week(entry)
    if week:
        # Same hours on several days share one row: "Daily 10:00–00:00".
        table = "".join(f'<tr><th scope="row">{esc(label)}</th><td>{esc(hours)}</td></tr>' for label, hours in hours_summary(week))
        content = f'<div class="table-wrap hours"><table><tbody>{table}</tbody></table></div>'
    elif days:
        table = "".join(f'<tr><th scope="row">{esc(day["day"])}</th><td>{esc(day["hours"])}</td></tr>' for day in days)
        content = f'<div class="table-wrap hours"><table><tbody>{table}</tbody></table></div>'
    else:
        content = f'<p>{esc(entry["summary"])}</p>'
    source = esc(entry.get("info_url") or "https://www.coffeeshopdirect.com/")
    return f"""
    <section id="hours">
      <h2 class="has-icon"><img src="{HOURS_ICON}" alt="" width="160" height="160" loading="lazy" decoding="async">Opening hours</h2>
      {content}
      <p class="muted">Dutch time. From <a href="{source}" rel="nofollow noopener" target="_blank">coffeeshopdirect.com</a>, checked {esc(checked)}. Hours change, so check before you go.</p>
    </section>"""


def city_page(ds: Dataset, city: Dict[str, Any]) -> str:
    shop_rows = []
    for shop in city["shops"]:
        week = hours_attr(ds, shop)
        status = f'<small class="open-status" data-hours="{week}" data-hours-short hidden></small>' if week else ""
        shop_rows.append(
            f'<tr><td><span class="shop-cell">{logo_html(shop, 32)}<span><a href="{shop["path"]}">{esc(shop["name"])}</a>{status}</span></span></td>'
            f'<td class="num">{shop["strain_count"]}</td><td class="num">{per_gram(shop["median"])}</td>'
            f'<td class="num">{per_gram(shop["low"])}</td><td class="num">{esc(fmt_date(shop["latest"]))}{OLD_NOTE if shop["old_menu"] else ""}</td></tr>'
        )
    top = []
    for key, shop_ids in city["top_strains"]:
        here = [r for r in ds.strains[key]["rows"]
                if r["_cmp"] is not None and ds.shops[str(r["shop_id"])]["city_slug"] == city["slug"]]
        prices = [r["_cmp"] for r in here if not r["_cali"]] or [r["_cmp"] for r in here]
        strain = ds.strains[key]
        compare_url = live_url("database.html", explore="1", detail="strain", strain=strain["name"], filter_city=city["name"])
        typical = median(prices)
        top.append({"name": strain["name"], "href": compare_url, "amount": len(shop_ids), "value": plural(len(shop_ids), "shop"),
                    "meta": f"typical {per_gram(typical)} · compare in {city['name']}" if typical is not None else f"compare in {city['name']}"})
    # Where the city is: this city highlighted, the others small.
    locator = []
    for other in ds.cities.values():
        point = city_point(other)
        if point:
            mine = other["slug"] == city["slug"]
            locator.append({"lat": point[0], "lng": point[1], "size": 1.0 if mine else 0.0, "band": "here" if mine else "other",
                            "href": other["path"], "label": other["name"]})
    body = f"""
    <header class="hero hero-city">
      <div class="hero-split"><div>
      <p class="eyebrow">Coffeeshop menus</p>
      <h1>Coffeeshops in {esc(city["name"])}</h1>
      <p class="lead">{plural(len(city["shops"]), "coffeeshop")} with published menus, {city["listing_count"]:,} listings and {city["strain_count"]:,} different strains. Typical price {per_gram(city["median"])}{f", Cali {per_gram(city['cali_median'])}" if city["cali_median"] else ""}.</p>
      <div class="actions">
        <a class="button primary" href="{esc(live_url("map.html", city=city["name"], filter_city=city["name"], source="static"))}">Open the {esc(city["name"])} map</a>
        <a class="button" href="{esc(live_url("database.html", explore="1", filter_city=city["name"], browser="shops"))}">Browse menus</a>
      </div>
      </div>{nl_map(locator, css="is-locator") if locator else ""}</div>
      <div class="kpis">
        {kpi("Coffeeshops", f"{len(city['shops']):,}", "with published menus", "shops")}
        {kpi("Typical price", per_gram(city["median"]), f'Median listing · Cali {per_gram(city["cali_median"])}' if city["cali_median"] else "Median listing", "price", True)}
        {kpi("Cheapest listing", per_gram(city["low"]), f'National typical {per_gram(ds.national)}', "low")}
        {kpi("Strains", f"{city['strain_count']:,}", f"{city['listing_count']:,} listings", "strains")}
      </div>
    </header>
    <section>
      <h2>All {esc(city["name"])} coffeeshops with menus</h2>
      <div class="table-wrap"><table>
        <thead><tr><th scope="col">Coffeeshop</th><th scope="col" class="num">Strains</th><th scope="col" class="num">Typical</th><th scope="col" class="num">Cheapest</th><th scope="col" class="num">Menu date</th></tr></thead>
        <tbody>{"".join(shop_rows)}</tbody>
      </table></div>
    </section>
    <section class="panel">
      <p class="eyebrow">On the most menus</p>
      <h2>Most listed strains in {esc(city["name"])}</h2>
      {bars(top)}
    </section>"""
    return page(
        path=city["path"],
        title=f"Coffeeshops in {city['name']} – menus and prices | Budfinder",
        description=(f"Compare {len(city['shops'])} coffeeshops in {city['name']}: {city['strain_count']:,} strains, "
                     f"typical price {per_gram(city['median'])}."),
        crumbs=[("Home", "/"), ("Coffeeshops", "/coffeeshops/"), (city["name"], city["path"])],
        body=body, dataset=ds, hours=any(hours_attr(ds, shop) for shop in city["shops"]),
    )


def cities_index(ds: Dataset) -> str:
    cities = [c for c in ds.cities.values() if c["median"] is not None]
    most = max([len(c["shops"]) for c in cities] or [1])
    rows, dots = [], []
    for city in sorted(cities, key=lambda c: (c["median"], c["name"].lower())):
        band = price_band(city["median"], ds.national)
        rows.append({"name": city["name"], "href": city["path"], "amount": city["median"], "value": per_gram(city["median"]),
                     "meta": f'{plural(len(city["shops"]), "shop")} · {city["strain_count"]:,} strains', "band": band})
        point = city_point(city)
        if point:
            dots.append({"lat": point[0], "lng": point[1], "size": len(city["shops"]) / most, "band": band or "about",
                         "href": city["path"], "label": f'{city["name"]}: typical {per_gram(city["median"])}, {plural(len(city["shops"]), "shop")}'})
    body = f"""
    <header class="hero">
      <p class="eyebrow">Coffeeshop menus</p>
      <h1>Coffeeshops in the Netherlands</h1>
      <p class="lead">Menus and prices for {plural(len(ds.shops), "coffeeshop")} in {plural(len(ds.cities), "city", "cities")}.</p>
      <div class="kpis">
        {kpi("Coffeeshops", f"{len(ds.shops):,}", f'with menus in {plural(len(ds.cities), "city", "cities")}', "shops")}
        {kpi("Typical price", per_gram(ds.national), f"Median listing · Cali {per_gram(ds.national_cali)}" if ds.national_cali else "Median listing", "price", True)}
        {kpi("Menu listings", f"{len(ds.rows):,}", "strain-and-price entries", "listings")}
        {kpi("Strains", f"{len(ds.strains):,}", "different names on menus", "strains")}
      </div>
    </header>
    <section class="panel">
      <p class="eyebrow">Prices around the Netherlands</p>
      <h2>Typical price by city</h2>
      <p class="muted">Median listed price per gram in each city, cheapest first. The line marks the national typical price, {per_gram(ds.national)}. Choose a city for its coffeeshops.</p>
      <div class="map-split">
        {nl_map(dots, MAP_LEGEND.format(ref="national typical")) if dots else ""}
        {bars(rows, ds.national, "the national typical price")}
      </div>
    </section>"""
    return page(
        path="/coffeeshops/",
        title="Coffeeshops in the Netherlands by city – menus and prices | Budfinder",
        description=f"Browse menus and prices for {len(ds.shops)} Dutch coffeeshops in {len(ds.cities)} cities, including Amsterdam, Rotterdam and Den Haag.",
        crumbs=[("Home", "/"), ("Coffeeshops", "/coffeeshops/")],
        body=body, dataset=ds,
    )


def strains_index(ds: Dataset) -> str:
    published = sorted((s for s in ds.strains.values() if s["published"]), key=lambda s: s["name"].lower())
    letters: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for strain in published:
        first = strain["name"][:1].upper()
        letters[first if first.isalpha() else "#"].append(strain)
    order = sorted(letters, key=lambda k: (k != "#", k))
    jump = " ".join(f'<a href="#letter-{esc(k if k != "#" else "num")}">{esc(k)}</a>' for k in order)
    groups = []
    for letter in order:
        items = "".join(
            f'<li><a href="{s["path"]}">{esc(s["name"])}</a> <span>{len(s["shop_ids"])} shops · {per_gram(s["median"])}</span></li>'
            for s in letters[letter]
        )
        groups.append(f'<section id="letter-{esc(letter if letter != "#" else "num")}"><h2>{esc(letter)}</h2><ul class="az-list">{items}</ul></section>')
    popular = sorted(published, key=lambda s: (-len(s["shop_ids"]), s["name"].lower()))[:10]
    popular_html = bars([{"name": s["name"], "href": s["path"], "amount": len(s["shop_ids"]),
                          "value": plural(len(s["shop_ids"]), "shop"), "meta": f'typical {per_gram(s["median"])}'}
                         for s in popular])
    body = f"""
    <header class="hero">
      <p class="eyebrow">Strain prices</p>
      <h1>Cannabis strains in Dutch coffeeshops</h1>
      <p class="lead">Prices for {plural(len(published), "strain")} listed by at least {MIN_STRAIN_SHOPS} coffeeshops.</p>
      <nav class="jump" aria-label="Jump to letter">{jump}</nav>
    </header>
    <section class="panel"><p class="eyebrow">On the most menus</p><h2>Most widely listed</h2>{popular_html}</section>
    {"".join(groups)}"""
    return page(
        path="/strains/",
        title="Strain prices in Dutch coffeeshops, A–Z | Budfinder",
        description=f"Compare prices for {len(published)} strains across Dutch coffeeshop menus, from Amnesia Haze to White Widow.",
        crumbs=[("Home", "/"), ("Strains", "/strains/")],
        body=body, dataset=ds,
    )


# ---------------------------------------------------------------- output

class Output:
    """Update the generated pages in place.

    Unchanged pages are left untouched (so they keep their dates and need no
    upload), changed ones are overwritten, and only pages that are no longer
    produced are removed. The folders themselves are never deleted and made
    again: doing that made iCloud Drive leave empty "name 2" copies behind.
    Any other leftover empty folder inside the generated folders is removed too.
    """

    def __init__(self, root: Path):
        self.root = root
        self.expected: set = set()
        self.written = 0
        self.unchanged = 0
        for name in GENERATED_DIRS:
            target = root / name
            if target.exists() and any(target.iterdir()) and not (target / MARKER_FILE).exists():
                raise SystemExit(f"{target} exists but was not created by this script; refusing to replace it.")
            target.mkdir(parents=True, exist_ok=True)
            self.write(target / MARKER_FILE, "Generated by build_static_pages.py; safe to delete.\n")

    def write(self, path: Path, content: str) -> None:
        self.expected.add(path)
        data = content.encode("utf-8")
        if path.is_file() and path.read_bytes() == data:
            self.unchanged += 1
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.written += 1

    def remove_stale(self) -> int:
        """Delete files this run did not write, then any empty folders, deepest first."""
        removed = 0
        for name in GENERATED_DIRS:
            for path in sorted((self.root / name).rglob("*"), key=lambda p: len(p.parts), reverse=True):
                try:
                    if path.is_dir() and not path.is_symlink():
                        if not any(path.iterdir()):
                            path.rmdir()
                    elif path not in self.expected:
                        path.unlink()
                        removed += 1
                except OSError:
                    continue  # a sync tool may be busy with it; the next run tidies it up
        return removed


def sitemap(ds: Dataset, out: Output) -> int:
    lastmod = ds.exported.strftime("%Y-%m-%d")
    urls = [("/", "daily"), ("/map.html", "weekly"), ("/database.html", "daily"),
            ("/coffeeshops/", "weekly"), ("/strains/", "weekly")]
    urls += [(c["path"], "weekly") for c in sorted(ds.cities.values(), key=lambda c: c["path"])]
    urls += [(s["path"], "weekly") for s in sorted(ds.shops.values(), key=lambda s: s["path"])]
    urls += [(s["path"], "weekly") for s in sorted(ds.strains.values(), key=lambda s: s.get("path", "")) if s["published"] and s["indexed"]]
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    lines += [f"  <url><loc>{SITE}{esc(path)}</loc><lastmod>{lastmod}</lastmod><changefreq>{freq}</changefreq></url>"
              for path, freq in urls]
    lines.append("</urlset>")
    out.write(out.root / "sitemap.xml", "\n".join(lines) + "\n")
    return len(urls)


def shop_pages_json(ds: Dataset) -> str:
    """Where each shop's and city's page lives, so the map, search and Menus & prices can link to them."""
    order = lambda item: (0, int(item[0])) if item[0].isdigit() else (1, item[0])
    cities = sorted(ds.cities.values(), key=lambda c: c["path"])
    return json.dumps({
        "shops": {shop_id: shop["path"] for shop_id, shop in sorted(ds.shops.items(), key=order)},
        "cities": {city["name"].lower(): city["path"] for city in cities},
        # The middle of each city's coffeeshops, for the homepage map: [latitude, longitude].
        "points": {city["name"].lower(): point for city in cities if (point := city_point(city))},
    }, ensure_ascii=False, indent=1) + "\n"


def city_point(city: Dict[str, Any]) -> Optional[List[float]]:
    coords = []
    for shop in city["shops"]:
        try:
            lat, lng = float(shop.get("lat")), float(shop.get("lng"))
        except (TypeError, ValueError):
            continue
        if 50 < lat < 54 and 3 < lng < 8:  # inside the Netherlands
            coords.append((lat, lng))
    if not coords:
        return None
    return [round(sum(c[0] for c in coords) / len(coords), 4), round(sum(c[1] for c in coords) / len(coords), 4)]


def unused_loose_images(root: Path, paths: set) -> set:
    """Images loose in images/ that no page, style, script or data file names.

    Source files land there (the full-size PNG a .webp was made from, an old hero),
    so they stay on this computer instead of being uploaded. Images in subfolders
    (logos, key figures, strains) are named by code, so those are always sent."""
    loose = {path for path in paths if path.parent == root / "images"}
    if not loose:
        return set()
    # SVGs count as text too: one may draw in another image. The release list itself
    # names every image it last sent, so it doesn't count.
    release = root / "database" / "release.json"
    text = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in paths
                     if path != release and (path.suffix.lower() == ".svg" or path.suffix.lower() not in IMAGE_SUFFIXES))
    return {path for path in loose if path.name not in text}


def write_release(root: Path, generated: set, dataset: Dataset) -> None:
    """Describe the exact public snapshot so partial uploads can be detected."""
    paths = set(generated)
    # favicon.ico and apple-touch-icon.png: the Budfinder badge for anything that asks for the default addresses.
    for name in ("robots.txt", ".htaccess", "sw.js", "favicon.ico", "apple-touch-icon.png"):
        if (root / name).is_file():
            paths.add(root / name)
    # Every page in the site root (index, map, database, skunkworks, 404 and any added later).
    paths.update(path for path in root.glob("*.html") if path.is_file())
    for folder, patterns in (("scripts", ("*.js",)), ("styles", ("*.css",)),
                             ("database", ("*.json", "*.csv"))):
        for pattern in patterns:
            paths.update((root / folder).glob(pattern))
    paths.update((root / "database" / "locations").glob("*.csv"))
    paths.update((root / "database" / "locations").glob("*.json"))
    # Images too, so a new shop logo is uploaded with everything else.
    for folder in ("images", "static"):
        paths.update(path for path in (root / folder).rglob("*")
                     if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES and not path.name.startswith("."))
    paths -= unused_loose_images(root, paths)
    target = root / "database" / "release.json"
    files = {}
    for path in sorted(paths):
        if path.name == MARKER_FILE or path == target or path.name == "csd.csv":
            continue
        files[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    snapshot = dataset.summary.get("exported_at_utc", "")
    fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    release = {
        "release_id": f"{snapshot}-{fingerprint}",
        "exported_at_utc": snapshot,
        "counts": {"shops": len(dataset.shops), "listings": len(dataset.rows),
                   "strains": len(dataset.strains), "cities": len(dataset.cities)},
        "files": files,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                     prefix=".release-", suffix=".tmp", delete=False) as handle:
        handle.write(json.dumps(release, indent=2) + "\n")
        temporary = Path(handle.name)
    try:
        temporary.chmod(0o644)  # temp files start private; the web server must be able to read uploads
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def build(root: Path) -> Dict[str, int]:
    ds = Dataset(root)
    out = Output(root)
    out.write(root / "coffeeshops" / "index.html", cities_index(ds))
    for city in ds.cities.values():
        out.write(root / city["path"].strip("/") / "index.html", city_page(ds, city))
    for shop in ds.shops.values():
        out.write(root / shop["path"].strip("/") / "index.html", shop_page(ds, shop))
    out.write(root / "strains" / "index.html", strains_index(ds))
    published = [s for s in ds.strains.values() if s["published"]]
    for strain in published:
        out.write(root / strain["path"].strip("/") / "index.html", strain_page(ds, strain))
    out.write(root / "database" / SHOP_PAGES_FILE, shop_pages_json(ds))
    urls = sitemap(ds, out)
    removed = out.remove_stale()
    write_release(root, out.expected, ds)
    return {"cities": len(ds.cities), "shops": len(ds.shops), "strains": len(published), "sitemap_urls": urls,
            "files_written": out.written, "files_unchanged": out.unchanged, "files_removed": removed}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent), help="website root (default: this folder)")
    args = parser.parse_args()
    counts = build(Path(args.root))
    print("Static pages written: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
