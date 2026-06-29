#!/usr/bin/env python3
"""
Busbud Canada route -> company extractor.

What it does:
1) Discovers Busbud route pages for Canada from either:
   - Busbud's route sitemap index (broadest / slowest), or
   - the Canada country page and linked route pages (faster / less exhaustive)
2) Opens each route page.
3) Extracts origin, destination, daily departures, avg price/duration, and bus companies.
4) Writes:
   - routes.csv: one row per route
   - company_routes.csv: one row per company-route pair
   - companies.csv: one row per company with count of routes found

Notes:
- This only reads public Busbud pages. For production / real-time inventory, use Busbud's partner API.
- Keep the delay high and max routes low while testing.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import html
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

import requests
from bs4 import BeautifulSoup

BASE = "https://www.busbud.com"
DEFAULT_COUNTRY_PAGE = "https://www.busbud.com/en-ca/country/ca"
DEFAULT_ROUTE_SITEMAP_INDEX = "https://www.busbud.com/busbud-sitemaps/sitemap_index_route.xml"

HEADERS = {
    # Change the contact email in args to something real for your use.
    "User-Agent": "ZauiRouteResearchBot/0.1 (+contact: david.penner@zaui.com; respectful public-page research)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-CA,en;q=0.9",
}

ROUTE_URL_RE = re.compile(r"/([a-z]{2}(?:-[a-z]{2})?)/bus-[^/]+-[^/]+/r/([^/?#]+)", re.I)
CITY_URL_RE = re.compile(r"/([a-z]{2}(?:-[a-z]{2})?)/bus-[^/]+/c/([^/?#]+)", re.I)

# Conservative junk filter so we do not accidentally output FAQ labels as company names.
COMPANY_STOPWORDS = {
    "bus", "train", "shuttle", "van", "carpool", "search", "book", "tickets", "schedules",
    "canada", "united states", "price", "booking link", "recommended", "vehicle type", "operated by",
    "image", "busbud", "today", "tomorrow", "more dates", "actions", "check schedules",
}

@dataclass
class RouteRecord:
    origin: str
    destination: str
    route_url: str
    vehicle_type: str
    companies: str
    company_count: int
    avg_price: str
    avg_duration: str
    daily_departures: str
    domestic_canada: str
    extraction_method: str
    fetched_at_utc: str


class CachedSession:
    def __init__(self, cache_dir: Path, delay: float, timeout: int, user_agent: Optional[str] = None):
        self.cache_dir = cache_dir
        self.delay = delay
        self.timeout = timeout
        self.session = requests.Session()
        self.headers = dict(HEADERS)
        if user_agent:
            self.headers["User-Agent"] = user_agent
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(self, url: str) -> Path:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{key}.bin"

    def get(self, url: str, use_cache: bool = True) -> bytes:
        path = self._cache_path(url)
        if use_cache and path.exists():
            return path.read_bytes()

        # Polite jitter avoids hammering a site with clock-like traffic.
        if self.delay:
            time.sleep(self.delay + random.random() * min(0.75, self.delay))

        r = self.session.get(url, headers=self.headers, timeout=self.timeout)
        r.raise_for_status()
        content = r.content
        if url.endswith(".gz"):
            content = gzip.decompress(content)
        path.write_bytes(content)
        return content


def clean_text(value: str) -> str:
    value = html.unescape(value or "")
    value = unicodedata.normalize("NFKC", value)
    value = re.sub(r"\s+", " ", value).strip(" \t\n\r:,-")
    return value


def normalize_company(value: str) -> Optional[str]:
    value = clean_text(value)
    value = re.sub(r"^(Image:\s*)", "", value, flags=re.I).strip()
    value = re.sub(r"\s+\+\s+", " + ", value)
    value = value.strip("•|,.; ")
    if not value or len(value) < 2:
        return None
    if value.lower() in COMPANY_STOPWORDS:
        return None
    # Drop obvious sentences / labels.
    if len(value.split()) > 8 and not re.search(r"\b(express|bus|coach|lines|trailways|northland|ebus|rider|megabus|flix|orleans|maritime|maheux|red arrow)\b", value, re.I):
        return None
    return value


def absolutize(url: str, base: str = BASE) -> str:
    return urllib.parse.urljoin(base, url.split("#", 1)[0])


def is_route_url(url: str, locale: str = "en-ca") -> bool:
    parsed = urllib.parse.urlparse(url)
    if not parsed.netloc.endswith("busbud.com"):
        return False
    m = ROUTE_URL_RE.search(parsed.path)
    if not m:
        return False
    if locale and m.group(1).lower() != locale.lower():
        return False
    return True


def sitemap_locs(xml_bytes: bytes) -> list[str]:
    root = ET.fromstring(xml_bytes)
    locs: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("loc") and elem.text:
            locs.append(elem.text.strip())
    return locs


def discover_from_sitemaps(client: CachedSession, sitemap_index_url: str, locale: str, limit_sitemaps: Optional[int] = None) -> Iterator[str]:
    """Recursively read Busbud sitemap index files and yield route URLs."""
    seen_sitemaps: set[str] = set()
    seen_urls: set[str] = set()

    def walk(sitemap_url: str, depth: int = 0) -> Iterator[str]:
        if sitemap_url in seen_sitemaps:
            return
        if limit_sitemaps is not None and len(seen_sitemaps) >= limit_sitemaps:
            return
        seen_sitemaps.add(sitemap_url)
        try:
            content = client.get(sitemap_url)
            locs = sitemap_locs(content)
        except Exception as exc:
            print(f"WARN sitemap failed: {sitemap_url} ({exc})", file=sys.stderr)
            return

        # Sitemap indexes point to other XML files; URL sets point to actual pages.
        for loc in locs:
            if loc.endswith(".xml") or loc.endswith(".xml.gz"):
                yield from walk(loc, depth + 1)
            else:
                url = absolutize(loc)
                if url not in seen_urls and is_route_url(url, locale=locale):
                    seen_urls.add(url)
                    yield url

    yield from walk(sitemap_index_url)


def soup_from_bytes(content: bytes) -> BeautifulSoup:
    # Busbud pages are UTF-8 HTML.
    return BeautifulSoup(content.decode("utf-8", errors="replace"), "lxml")


def discover_from_country_page(client: CachedSession, country_url: str, locale: str, crawl_linked_route_pages: bool, max_pages: int) -> Iterator[str]:
    """Seed route URLs from /country/ca and optionally expand by following route-page links."""
    queue: list[str] = [country_url]
    seen_pages: set[str] = set()
    yielded: set[str] = set()

    while queue and len(seen_pages) < max_pages:
        url = queue.pop(0)
        if url in seen_pages:
            continue
        seen_pages.add(url)
        try:
            soup = soup_from_bytes(client.get(url))
        except Exception as exc:
            print(f"WARN discovery page failed: {url} ({exc})", file=sys.stderr)
            continue

        for a in soup.find_all("a", href=True):
            href = absolutize(a["href"])
            if is_route_url(href, locale=locale):
                if href not in yielded:
                    yielded.add(href)
                    yield href
                if crawl_linked_route_pages and href not in seen_pages and len(seen_pages) + len(queue) < max_pages:
                    queue.append(href)


def extract_next_data_json(soup: BeautifulSoup) -> dict:
    script = soup.find("script", id="__NEXT_DATA__")
    if not script or not script.string:
        return {}
    try:
        return json.loads(script.string)
    except Exception:
        return {}


def extract_jsonld(soup: BeautifulSoup) -> list[dict]:
    out = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text(" ", strip=True)
        if not raw:
            continue
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                out.extend([x for x in data if isinstance(x, dict)])
            elif isinstance(data, dict):
                out.append(data)
        except Exception:
            pass
    return out


def text_after_heading(soup: BeautifulSoup, heading_regex: re.Pattern, max_chars: int = 2000) -> tuple[str, list[str]]:
    """Return text and link labels in the content immediately after a matching FAQ heading."""
    heading_tags = {"h1", "h2", "h3", "h4", "h5", "summary", "dt"}
    for tag in soup.find_all(list(heading_tags)):
        t = clean_text(tag.get_text(" ", strip=True))
        if not heading_regex.search(t):
            continue
        chunks: list[str] = []
        links: list[str] = []
        for sib in tag.next_siblings:
            name = getattr(sib, "name", None)
            if name in heading_tags:
                break
            if hasattr(sib, "find_all"):
                links.extend([clean_text(a.get_text(" ", strip=True)) for a in sib.find_all("a")])
                chunks.append(clean_text(sib.get_text(" ", strip=True)))
            else:
                chunks.append(clean_text(str(sib)))
            if sum(len(c) for c in chunks) >= max_chars:
                break
        return clean_text(" ".join(chunks))[:max_chars], links
    return "", []


def parse_origin_destination(soup: BeautifulSoup, url: str) -> tuple[str, str, str]:
    # Prefer H1, usually: "Bus from Toronto to Montreal: Tickets & Schedules".
    h1 = soup.find("h1")
    title_text = clean_text(h1.get_text(" ", strip=True) if h1 else "")
    if not title_text and soup.title:
        title_text = clean_text(soup.title.get_text(" ", strip=True))

    m = re.search(r"\b(?:Bus|Train|Shuttle|Van|Carpool)\s+from\s+(.+?)\s+to\s+(.+?)(?:[:|—|-]| from \$|$)", title_text, re.I)
    if m:
        origin = clean_text(m.group(1))
        dest = clean_text(m.group(2))
        vehicle = re.match(r"\b(Bus|Train|Shuttle|Van|Carpool)\b", title_text, re.I)
        return origin, dest, (vehicle.group(1).title() if vehicle else "")

    # Fallback: URL slug bus-origin-destination/r/geohash-geohash.
    parsed = urllib.parse.urlparse(url)
    m = re.search(r"/bus-([^/]+)/r/", parsed.path)
    if m:
        slug = urllib.parse.unquote(m.group(1))
        parts = slug.split("-")
        # This is a weak fallback because city names can contain hyphens.
        # We split in the middle only to avoid blank output.
        mid = len(parts) // 2
        origin = " ".join(parts[:mid]).title()
        dest = " ".join(parts[mid:]).title()
        return origin, dest, "Bus"

    return "", "", ""


def extract_metric(text: str, label_patterns: list[str]) -> str:
    for pat in label_patterns:
        m = re.search(pat, text, flags=re.I)
        if m:
            return clean_text(m.group(1))
    return ""


def extract_companies(soup: BeautifulSoup) -> tuple[list[str], str]:
    companies: list[str] = []
    methods: list[str] = []

    # 1) Route-specific FAQ question is the cleanest source.
    faq_regex = re.compile(r"which\s+bus\s+compan(?:y|ies).*(?:service|travel|operate|route)", re.I)
    faq_text, faq_links = text_after_heading(soup, faq_regex)
    if faq_links:
        for link in faq_links:
            c = normalize_company(link)
            if c:
                companies.append(c)
        methods.append("faq_links")

    if faq_text:
        patterns = [
            r"including services from\s+(.+?)(?:\.|$)",
            r"travel comfortably and safely with\s+(.+?)(?:\.|$)",
            r"you can travel with\s+(.+?)(?:\.|$)",
            r"operated by\s+(.+?)(?:\.|$)",
        ]
        for pat in patterns:
            for m in re.finditer(pat, faq_text, flags=re.I):
                raw = m.group(1)
                raw = re.sub(r"\s+and\s+", ", ", raw)
                for piece in re.split(r",|/|\bor\b", raw):
                    c = normalize_company(piece)
                    if c:
                        companies.append(c)
                        methods.append("faq_text")

    # 2) Next departures area sometimes contains "Operated by" names.
    page_text = clean_text(soup.get_text(" ", strip=True))
    departures = ""
    m = re.search(r"Next bus departures(.+?)(?:Compare \d+ ways|Find cheapest|About Bus|Frequently asked questions|$)", page_text, flags=re.I)
    if m:
        departures = m.group(1)[:5000]
        # Capture common operator strings before "Bus" vehicle type and around plus signs.
        # Example: "Red Arrow by Orléans Express + Orléans Express Bus ..."
        for op in re.findall(r"([A-Z][A-Za-zÀ-ÿ0-9&'.() -]{2,80}(?:\s+\+\s+[A-Z][A-Za-zÀ-ÿ0-9&'.() -]{2,80})?)\s+Bus\b", departures):
            c = normalize_company(op)
            if c:
                companies.append(c)
                methods.append("departure_table")

    # 3) Review/company cards directly above FAQ can include route-specific company reviews.
    # Avoid the generic "CA bus companies" footer by only reading around known route-review text.
    for img in soup.find_all(["img", "a"], attrs={"alt": True}):
        alt = clean_text(img.get("alt", ""))
        if alt.lower().startswith("image:"):
            alt = clean_text(alt[6:])
        if re.search(r"\b(Greyhound|FlixBus|Rider|Ebus|Northland|Megabus|Trailways|Orléans|Orleans|Express|Bus|Coach|Maheux|Maritime|Red Arrow)\b", alt, re.I):
            # Only include as weak evidence if it also appears near route-ticket price text.
            parent_text = clean_text(img.find_parent().get_text(" ", strip=True) if img.find_parent() else "")
            if re.search(r"ticket prices on this trip|rated .* on Busbud|reviews", parent_text, re.I):
                c = normalize_company(alt)
                if c:
                    companies.append(c)
                    methods.append("review_card")

    # Deduplicate while preserving order, and split combinations like A + B into each carrier too.
    final: list[str] = []
    seen = set()
    for c in companies:
        parts = [c]
        if " + " in c:
            parts.extend([p.strip() for p in c.split(" + ")])
        for p in parts:
            p = normalize_company(p)
            if not p:
                continue
            key = p.casefold()
            if key not in seen:
                seen.add(key)
                final.append(p)

    return final, "+".join(sorted(set(methods))) if methods else "none"


def route_domestic_canada_from_breadcrumbs(soup: BeautifulSoup) -> str:
    """Best-effort: returns yes/no/unknown based on breadcrumb content.

    It is intentionally conservative. Some route pages show only one country breadcrumb, so
    domestic-only filtering is best-effort unless Busbud exposes richer JSON on the page.
    """
    # JSON-LD breadcrumb sometimes contains itemListElement names.
    names: list[str] = []
    for obj in extract_jsonld(soup):
        if obj.get("@type") == "BreadcrumbList":
            for item in obj.get("itemListElement", []):
                if isinstance(item, dict):
                    name = item.get("name") or item.get("item", {}).get("name") if isinstance(item.get("item"), dict) else None
                    if name:
                        names.append(clean_text(str(name)))
    if not names:
        nav_text = clean_text(" ".join([a.get_text(" ", strip=True) for a in soup.find_all("a")[:80]]))
        # Not authoritative, but enough to avoid claiming certainty.
        if "Canada" in nav_text:
            return "unknown"
        return "unknown"
    country_mentions = [n for n in names if n.lower() in {"canada", "united states", "mexico"}]
    if country_mentions == ["Canada"]:
        return "unknown"  # one country mentioned, but endpoint country may be omitted
    if len(country_mentions) >= 2 and all(c == "Canada" for c in country_mentions):
        return "yes"
    if country_mentions and any(c != "Canada" for c in country_mentions):
        return "no"
    return "unknown"


def parse_route_page(client: CachedSession, route_url: str) -> RouteRecord:
    content = client.get(route_url)
    soup = soup_from_bytes(content)
    origin, destination, vehicle_type = parse_origin_destination(soup, route_url)
    companies, method = extract_companies(soup)

    page_text = clean_text(soup.get_text(" ", strip=True))
    avg_price = extract_metric(page_text, [
        r"Average Price\s*([$€£A-Z0-9 .,-]+?)\s+Average Duration",
        r"average price for this route is around\s+([$€£A-Z0-9 .,-]+)",
        r"Average price\s*([$€£A-Z0-9 .,-]+?)\s+Average duration",
    ])
    avg_duration = extract_metric(page_text, [
        r"Average Duration\s*([0-9dhm\s]+)",
        r"average bus travel time .*? is\s+([0-9dhm\s]+)",
        r"Travel time:\s*([0-9dhm\s]+)",
    ])
    daily_departures = extract_metric(page_text, [
        r"(\d+)\s+bus(?:es)?\s+available per day",
        r"(\d+)\s+bus per day",
        r"Frequency:\s*(\d+)\s+departures daily",
        r"Daily departures\s*(\d+)",
    ])

    return RouteRecord(
        origin=origin,
        destination=destination,
        route_url=route_url,
        vehicle_type=vehicle_type,
        companies="; ".join(companies),
        company_count=len(companies),
        avg_price=avg_price,
        avg_duration=avg_duration,
        daily_departures=daily_departures,
        domestic_canada=route_domestic_canada_from_breadcrumbs(soup),
        extraction_method=method,
        fetched_at_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def write_outputs(records: list[RouteRecord], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)

    route_path = output_dir / "routes.csv"
    with route_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(records[0]).keys()) if records else [
            "origin", "destination", "route_url", "vehicle_type", "companies", "company_count",
            "avg_price", "avg_duration", "daily_departures", "domestic_canada", "extraction_method", "fetched_at_utc"
        ])
        writer.writeheader()
        for rec in records:
            writer.writerow(asdict(rec))

    pair_rows: list[dict] = []
    company_counter: Counter[str] = Counter()
    route_examples: defaultdict[str, list[str]] = defaultdict(list)
    for rec in records:
        for company in [c.strip() for c in rec.companies.split(";") if c.strip()]:
            pair_rows.append({
                "company": company,
                "origin": rec.origin,
                "destination": rec.destination,
                "route_url": rec.route_url,
                "vehicle_type": rec.vehicle_type,
                "avg_price": rec.avg_price,
                "avg_duration": rec.avg_duration,
                "daily_departures": rec.daily_departures,
            })
            company_counter[company] += 1
            if len(route_examples[company]) < 5:
                route_examples[company].append(f"{rec.origin} -> {rec.destination}")

    with (output_dir / "company_routes.csv").open("w", newline="", encoding="utf-8") as f:
        fields = ["company", "origin", "destination", "route_url", "vehicle_type", "avg_price", "avg_duration", "daily_departures"]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(pair_rows)

    with (output_dir / "companies.csv").open("w", newline="", encoding="utf-8") as f:
        fields = ["company", "route_count_found", "example_routes"]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for company, count in company_counter.most_common():
            writer.writerow({
                "company": company,
                "route_count_found": count,
                "example_routes": "; ".join(route_examples[company]),
            })


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract companies operating Busbud Canada route pages.")
    parser.add_argument("--mode", choices=["country", "sitemap"], default="country",
                        help="country = faster seed crawl from /country/ca; sitemap = broad route sitemap crawl")
    parser.add_argument("--country-url", default=DEFAULT_COUNTRY_PAGE)
    parser.add_argument("--sitemap-index-url", default=DEFAULT_ROUTE_SITEMAP_INDEX)
    parser.add_argument("--locale", default="en-ca")
    parser.add_argument("--output-dir", default="busbud_canada_output")
    parser.add_argument("--cache-dir", default=".cache/busbud")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between uncached HTTP requests")
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--max-routes", type=int, default=200,
                        help="Safety cap. Increase gradually after validating output.")
    parser.add_argument("--limit-sitemaps", type=int, default=None,
                        help="Safety cap for sitemap XML files when testing sitemap mode")
    parser.add_argument("--crawl-linked-route-pages", action="store_true",
                        help="In country mode, follow route pages to discover more linked route pages")
    parser.add_argument("--max-discovery-pages", type=int, default=500)
    parser.add_argument("--only-with-companies", action="store_true",
                        help="Only write rows where at least one company was extracted")
    parser.add_argument("--user-agent", default=None,
                        help="Custom User-Agent. Include a contact email if you run this seriously.")
    args = parser.parse_args()

    client = CachedSession(Path(args.cache_dir), delay=args.delay, timeout=args.timeout, user_agent=args.user_agent)

    if args.mode == "sitemap":
        route_iter = discover_from_sitemaps(client, args.sitemap_index_url, args.locale, args.limit_sitemaps)
    else:
        route_iter = discover_from_country_page(
            client,
            args.country_url,
            args.locale,
            crawl_linked_route_pages=args.crawl_linked_route_pages,
            max_pages=args.max_discovery_pages,
        )

    records: list[RouteRecord] = []
    seen: set[str] = set()
    for route_url in route_iter:
        if route_url in seen:
            continue
        seen.add(route_url)
        if len(records) >= args.max_routes:
            break
        try:
            rec = parse_route_page(client, route_url)
            if args.only_with_companies and rec.company_count == 0:
                print(f"SKIP no companies: {route_url}", file=sys.stderr)
                continue
            records.append(rec)
            print(f"{len(records):>5} | {rec.origin} -> {rec.destination} | {rec.companies or 'NO COMPANIES'}")
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            print(f"WARN route failed: {route_url} ({exc})", file=sys.stderr)

    write_outputs(records, Path(args.output_dir))
    print(f"\nDone. Wrote {len(records)} route rows to {args.output_dir}/")
    print(f"- {args.output_dir}/routes.csv")
    print(f"- {args.output_dir}/company_routes.csv")
    print(f"- {args.output_dir}/companies.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
