"""Refresh Radish nutrition map live from https://www.myradish.com/nutritional-info.

Attempts lightweight HTTP DOM extraction first (fast, no browser required),
with Playwright fallback for JS-rendered pages and a copy-paste browser console
snippet for authenticated sessions.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Optional

import httpx
from bs4 import BeautifulSoup


NUTRITIONAL_INFO_URL = "https://www.myradish.com/nutritional-info"
_DRIVE_ID_RE = re.compile(r"(?:[?&]id=|/d/)([-\w]{25,})")
_RAW_DRIVE_URL_RE = re.compile(r"https?://drive\.google\.com/[^\s\"'<>]+")

BROWSER_CONSOLE_SNIPPET = r"""
// Paste into DevTools Console on https://www.myradish.com/nutritional-info
(() => {
  const map = {};
  const anchors = [...document.querySelectorAll('a[href*="drive.google.com"], button[data-url*="drive.google.com"]')];
  for (const el of anchors) {
    const href = el.getAttribute('href') || el.getAttribute('data-url') || '';
    const m = href.match(/[?&]id=([-\w]{25,})/) || href.match(/\/d\/([-\w]{25,})/);
    if (!m) continue;
    const row = el.closest('li, tr, .sqs-block-content, p, div');
    if (!row) continue;
    let label = (row.innerText || '')
      .replace(/\[?\s*View\s*\]?/gi, '')
      .replace(/\s+/g, ' ')
      .trim();
    if (!label || label.length > 120) continue;
    map[label] = m[1];
  }
  console.log(`Extracted ${Object.keys(map).length} Radish Drive file IDs`);
  copy(JSON.stringify(map, null, 2));
  console.log('Copied JSON map to clipboard! Save as data/radish_nutrition_map.json');
})();
""".strip()


def _clean_label(raw: str) -> str:
    label = re.sub(r"\[?\s*View\s*\]?", "", raw or "", flags=re.IGNORECASE)
    label = re.sub(r"\s+", " ", label).strip(" :-|\u2022\u00b7")
    return label


def parse_nutrition_map_html(html: str) -> dict[str, str]:
    """Extract dish_name -> Google Drive file_id pairs from /nutritional-info HTML."""
    soup = BeautifulSoup(html, "html.parser")
    result: dict[str, str] = {}

    # 1. Anchor / button links pointing to Google Drive
    for el in soup.find_all(["a", "button"]):
        href = el.get("href") or el.get("data-url") or el.get("data-href") or ""
        if "drive.google.com" not in str(href):
            continue
        match = _DRIVE_ID_RE.search(str(href))
        if not match:
            continue
        file_id = match.group(1)

        label = ""
        container = el.find_parent(["li", "tr", "p", "div"])
        if container:
            label = _clean_label(container.get_text(" ", strip=True))
        if not label:
            label = _clean_label(el.get_text(" ", strip=True))
        if label and len(label) <= 140:
            result[label] = file_id

    # 2. Fallback: look for Drive IDs embedded inside inline attributes/scripts
    if not result:
        for url_match in _RAW_DRIVE_URL_RE.finditer(html):
            url = url_match.group(0)
            id_match = _DRIVE_ID_RE.search(url)
            if not id_match:
                continue
            file_id = id_match.group(1)
            # Search a small window before the URL for a dish label
            start = max(0, url_match.start() - 200)
            window = re.sub(r"<[^>]+>", " ", html[start : url_match.start()])
            label = _clean_label(window.split("  ")[-1])
            if 3 <= len(label) <= 100 and "http" not in label.lower():
                result.setdefault(label, file_id)

    return dict(sorted(result.items()))


def fetch_live_nutrition_map(
    url: str = NUTRITIONAL_INFO_URL,
    *,
    timeout: float = 20.0,
    allow_playwright_fallback: bool = False,
    storage_state_path: Optional[str | Path] = None,
) -> dict[str, str]:
    """Fetch a fresh dish_name -> Drive file_id map directly from /nutritional-info."""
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
        parsed = parse_nutrition_map_html(resp.text)
        if parsed:
            return parsed

    if allow_playwright_fallback:
        return refresh_via_playwright(
            output_path=None,
            storage_state_path=storage_state_path,
            headless=True,
        )

    raise ValueError(
        "No Google Drive file IDs found in /nutritional-info HTML response "
        "(page may require JS rendering or authentication)."
    )


def refresh_via_playwright(
    output_path: str | Path | None = "data/radish_nutrition_map.json",
    *,
    storage_state_path: str | Path | None = None,
    headless: bool = True,
) -> dict[str, str]:
    """Extract dish_name -> Drive file_id pairs using Playwright."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        kwargs: dict[str, object] = {}
        if storage_state_path and Path(storage_state_path).exists():
            kwargs["storage_state"] = str(storage_state_path)
        context = browser.new_context(**kwargs)
        page = context.new_page()
        page.goto(NUTRITIONAL_INFO_URL, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_selector('a[href*="drive.google.com"], [data-href*="drive.google.com"]', timeout=20000)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:  # noqa: BLE001
            pass

        extracted: dict[str, str] = page.evaluate(
            """() => {
              const map = {};
              const els = [...document.querySelectorAll('a[href*="drive.google.com"], [data-href*="drive.google.com"]')];
              for (const el of els) {
                const href = el.getAttribute('href') || el.getAttribute('data-href') || '';
                const m = href.match(/[?&]id=([-\\w]{25,})/) || href.match(/\\/d\\/([-\\w]{25,})/);
                if (!m) continue;
                const container = el.closest('li, tr, p, .sqs-block-content, div');
                if (!container) continue;
                const label = (container.innerText || '')
                  .replace(/\\[?\\s*View\\s*\\]?/gi, '')
                  .replace(/\\s+/g, ' ')
                  .trim();
                if (label && label.length <= 120) map[label] = m[1];
              }
              return map;
            }"""
        )
        browser.close()

    cleaned: dict[str, str] = {}
    for k, v in extracted.items():
        clean_k = _clean_label(k)
        if clean_k and len(v) >= 20:
            cleaned[clean_k] = v

    sorted_map = dict(sorted(cleaned.items()))
    if not sorted_map:
        raise ValueError("Playwright extracted 0 Drive mappings from /nutritional-info; refusing to overwrite map.")
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(sorted_map, indent=2, ensure_ascii=False), encoding="utf-8")
    return sorted_map


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh Radish Nutrition Facts Drive ID map live.")
    parser.add_argument("--out", default="data/radish_nutrition_map.json", help="Output JSON path")
    parser.add_argument("--storage-state", default=None, help="Optional Playwright storage_state.json")
    parser.add_argument("--headed", action="store_true", help="Launch visible browser window")
    parser.add_argument("--playwright", action="store_true", help="Force Playwright rendering")
    parser.add_argument("--print-snippet", action="store_true", help="Print browser DevTools console snippet")
    args = parser.parse_args()

    if args.print_snippet:
        print(BROWSER_CONSOLE_SNIPPET)
        return

    if args.playwright or args.headed:
        fresh = refresh_via_playwright(args.out, storage_state_path=args.storage_state, headless=not args.headed)
    else:
        fresh = fetch_live_nutrition_map(allow_playwright_fallback=True, storage_state_path=args.storage_state)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(fresh, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved {len(fresh)} live dish mappings to {args.out}")


if __name__ == "__main__":
    main()
