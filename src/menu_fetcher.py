"""Fetches and parses today's lunch menu from https://www.myradish.com/czi-menu."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup, Tag


MENU_URL = "https://www.myradish.com/czi-menu"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")

KNOWN_STATIONS = (
    "OMNIVORE",
    "HERBIVORE",
    "FAST FARE",
    "FASTFARE",
    "SALAD BAR",
    "SOUP",
    "DESSERT",
    "GLOBAL",
    "GRILL",
    "SPECIALS",
    "COMPOSED SALADS",
    "SIDES",
    "HOT BAR",
    "PLATED",
)

_DIETARY_TAG_RE = re.compile(r"\b(GF|DF|V|VG|VEGAN|VEGETARIAN|NF|SF|SPICY)\b")
_DATE_RE = re.compile(
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)?[,\s]*"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2}(?:,?\s+\d{4})?",
    re.IGNORECASE,
)
_SHORT_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\b")
_TIME_WINDOW_RE = re.compile(
    r"\b(\d{1,2}:\d{2}\s*(?:AM|PM)\s*[-\u2013\u2014to]+\s*\d{1,2}:\d{2}\s*(?:AM|PM))\b",
    re.IGNORECASE,
)


@dataclass
class ParsedMenuDish:
    slot: str
    station: str
    dish_name: str
    raw_label: str
    description: Optional[str] = None
    dietary_tags: list[str] = field(default_factory=list)


@dataclass
class ParsedMenu:
    date: str
    lunch_window: str
    source_url: str
    items: list[ParsedMenuDish]


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def _extract_station(line: str) -> Optional[str]:
    upper = line.upper().strip(" :-|\u2013\u2014")
    for station in KNOWN_STATIONS:
        if upper == station or upper.startswith(station + " ") or upper.startswith(station + ":"):
            return station.replace("FASTFARE", "FAST FARE")
    return None


def _extract_dietary_tags(text: str) -> tuple[str, list[str]]:
    tags: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        inner = match.group(1)
        tokens = [t.strip().upper() for t in re.split(r"[,/\s]+", inner) if t.strip()]
        if tokens and all(_DIETARY_TAG_RE.fullmatch(t) for t in tokens):
            tags.extend(tokens)
            return ""
        return match.group(0)

    cleaned = re.sub(r"\(([^)]{1,24})\)", _collect, text)
    cleaned = re.sub(r"\[([^\]]{1,24})\]", _collect, cleaned)
    deduped = list(dict.fromkeys(tags))
    return _clean_text(cleaned).strip(" -|\u2022"), deduped


def _is_noise_line(line: str) -> bool:
    low = line.lower()
    noise_phrases = (
        "skip to content",
        "powered by squarespace",
        "all rights reserved",
        "privacy policy",
        "menu subject to change",
        "consumming raw",
        "consuming raw",
        "nutritional info",
        "click here",
        "view menu",
        "contact us",
        "follow us",
        "copyright",
        "menu items may contain",
        "loading menu data",
        "we would love to hear",
        "share feedback",
        "have questions",
        "reach out to our team",
        "learn more about",
        "our approach",
        "meet the team",
        "food for the future of work",
        "@myradish.com",
        "account manager",
        "chef de cuisine",
        "sous chef",
    )
    if len(line) < 3 or len(line) > 180:
        return True
    if any(phrase in low for phrase in noise_phrases):
        return True
    if re.match(r"^lunch\s*:\s*\d{1,2}:\d{2}", low):
        return True
    if low in {"home", "menu", "about", "catering", "nutrition", "lunch", "dinner", "cart", "login", "view"}:
        return True
    return False


def _clean_dish_line(line: str) -> tuple[str, Optional[str], list[str]]:
    # Split off inline description after " - ", " — ", or ":"
    name_part = line
    desc_part: Optional[str] = None
    for sep in (" \u2014 ", " \u2013 ", " - "):
        if sep in line:
            left, right = line.split(sep, 1)
            if 3 <= len(left.strip()) <= 90 and len(right.strip()) >= 8:
                name_part, desc_part = left.strip(), right.strip()
                break

    # Strip leading bullets or station labels
    name_part = re.sub(r"^[\u2022\u00b7*\-]+\s*", "", name_part).strip()
    name_part, tags = _extract_dietary_tags(name_part)
    if desc_part:
        desc_part, desc_tags = _extract_dietary_tags(desc_part)
        for t in desc_tags:
            if t not in tags:
                tags.append(t)
    return name_part, desc_part, tags


def _parse_date(full_text: str, fallback_date: Optional[str] = None) -> str:
    match = _DATE_RE.search(full_text)
    if match:
        return _clean_text(match.group(0)).strip(",")
    short_match = _SHORT_DATE_RE.search(full_text)
    if short_match:
        return short_match.group(1)
    if fallback_date:
        return fallback_date
    return datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d")


def _parse_lunch_window(full_text: str) -> str:
    match = _TIME_WINDOW_RE.search(full_text)
    if match:
        return _clean_text(match.group(1)).replace("\u2013", "-").replace("\u2014", "-")
    return "11:30 AM - 1:30 PM"


def parse_menu_html(
    html: str,
    *,
    source_url: str = MENU_URL,
    fallback_date: Optional[str] = None,
) -> ParsedMenu:
    """Parse Squarespace-rendered HTML from /czi-menu into structured dishes."""
    soup = BeautifulSoup(html, "html.parser")

    # Remove non-content elements
    for tag in soup.find_all(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()

    main_node: Tag = soup.find("main") or soup.find(id="page") or soup.body or soup
    full_text = _clean_text(main_node.get_text(" ", strip=True))
    menu_date = _parse_date(full_text, fallback_date=fallback_date)
    lunch_window = _parse_lunch_window(full_text)

    # Walk block-level elements in document order
    lines: list[tuple[str, str]] = []
    for elem in main_node.find_all(["h1", "h2", "h3", "h4", "p", "li", "div"]):
        # Skip container divs that wrap child blocks
        if elem.name == "div" and elem.find(["h1", "h2", "h3", "h4", "p", "li", "div"]):
            continue
        raw = _clean_text(elem.get_text(" ", strip=True))
        if not raw:
            continue
        lines.append((elem.name, raw))

    items: list[ParsedMenuDish] = []
    seen_norm: set[str] = set()
    current_station = "LUNCH"

    for tag_name, raw in lines:
        station = _extract_station(raw)
        if station:
            current_station = station
            # If the heading also contains an inline dish after ':', keep parsing it
            if ":" in raw:
                after = _clean_text(raw.split(":", 1)[1])
                if not after or _is_noise_line(after):
                    continue
                raw = after
            else:
                continue

        if _is_noise_line(raw):
            continue
        # Skip pure date/window lines
        if _DATE_RE.fullmatch(raw.strip(" ,")) or _TIME_WINDOW_RE.fullmatch(raw.strip()):
            continue
        if re.fullmatch(r"(?i)lunch(?:\s+menu)?|today'?s\s+menu|czi\s+menu", raw):
            continue
        # Skip generic h1 page title
        if tag_name == "h1" and len(raw.split()) <= 5 and "menu" in raw.lower():
            continue

        dish_name, description, tags = _clean_dish_line(raw)
        if len(dish_name) < 3 or len(dish_name) > 100:
            continue
        # Avoid duplicates when Squarespace nests identical text blocks
        dedup_key = f"{current_station.lower()}::{dish_name.lower()}"
        if dedup_key in seen_norm:
            continue
        seen_norm.add(dedup_key)

        slot = current_station if current_station != "LUNCH" else "LUNCH"
        items.append(
            ParsedMenuDish(
                slot=slot,
                station=current_station,
                dish_name=dish_name,
                raw_label=raw,
                description=description,
                dietary_tags=tags,
            )
        )

    return ParsedMenu(
        date=menu_date,
        lunch_window=lunch_window,
        source_url=source_url,
        items=items,
    )


def fetch_today_menu_via_playwright(
    url: str = MENU_URL,
    *,
    timeout: float = 45.0,
    storage_state_path: Optional[str] = None,
) -> ParsedMenu:
    """Render client-side JS on /czi-menu using Playwright and wait for menu data to load."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        kwargs: dict[str, object] = {}
        if storage_state_path:
            kwargs["storage_state"] = storage_state_path
        context = browser.new_context(**kwargs)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
        # Wait for the JS loader placeholder ("Loading menu data...") to clear
        try:
            page.wait_for_function(
                """() => {
                    const t = (document.body?.innerText || '').toLowerCase();
                    return t.length > 0 && !t.includes('loading menu data');
                }""",
                timeout=25000,
            )
        except Exception:  # noqa: BLE001
            # Give late fetches a brief grace window even if wording changes
            page.wait_for_timeout(4000)
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:  # noqa: BLE001
            pass
        html = page.content()
        final_url = page.url
        browser.close()
    return parse_menu_html(html, source_url=final_url)


def fetch_today_menu(
    url: str = MENU_URL,
    *,
    timeout: float = 20.0,
    allow_playwright_fallback: bool = False,
) -> ParsedMenu:
    """Fetch https://www.myradish.com/czi-menu and parse today's dishes."""
    if allow_playwright_fallback:
        try:
            rendered = fetch_today_menu_via_playwright(url, timeout=max(timeout, 45.0))
            if rendered.items:
                return rendered
        except ImportError:
            pass

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
        resp = client.get(url)
        resp.raise_for_status()
        needs_js = "loading menu data" in resp.text.lower()
        parsed = parse_menu_html(resp.text, source_url=str(resp.url))
        if (needs_js or not parsed.items) and allow_playwright_fallback:
            return fetch_today_menu_via_playwright(url, timeout=max(timeout, 45.0))
        return parsed
