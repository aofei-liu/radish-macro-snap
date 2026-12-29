"""Fetches Radish Nutrition Facts PNG images from Google Drive with strict validation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

import httpx


PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
WEBP_RIFF = b"RIFF"
WEBP_MARK = b"WEBP"


ImageFetchStatus = Literal["ok", "cached", "needs_auth", "error"]


@dataclass
class ImageFetchResult:
    file_id: str
    status: ImageFetchStatus
    image_bytes: Optional[bytes] = None
    content_type: Optional[str] = None
    sha256: Optional[str] = None
    drive_url: str = ""
    cache_path: Optional[str] = None
    detail: Optional[str] = None


def build_drive_thumbnail_url(file_id: str, width: int = 1200) -> str:
    return f"https://drive.google.com/thumbnail?sz=w{width}&id={file_id}"


def is_png_bytes(data: bytes) -> bool:
    """Strict PNG magic-byte verification (rejects HTML login walls)."""
    return len(data) >= 8 and data[:8] == PNG_MAGIC


def detect_image_format(data: bytes) -> Optional[str]:
    """Return image format ('png', 'jpeg', 'webp') or None if not a valid image."""
    if is_png_bytes(data):
        return "png"
    if len(data) >= 3 and data[:3] == JPEG_MAGIC:
        return "jpeg"
    if len(data) >= 12 and data[:4] == WEBP_RIFF and data[8:12] == WEBP_MARK:
        return "webp"
    return None


def looks_like_auth_wall(data: bytes, content_type: str = "", final_url: str = "") -> bool:
    """Detect Google Drive sign-in redirects or HTML payloads."""
    url_low = (final_url or "").lower()
    if "accounts.google.com" in url_low or "servicelogin" in url_low:
        return True
    ct_low = (content_type or "").lower()
    if "text/html" in ct_low:
        return True
    sample = data[:512].lstrip().lower()
    if sample.startswith((b"<!doctype html", b"<html", b"<head", b"<script")):
        return True
    return False


class DriveImageFetcher:
    """Downloads and caches Google Drive Nutrition Facts PNGs."""

    def __init__(
        self,
        cache_dir: str | Path = "data/images",
        *,
        timeout: float = 20.0,
        allow_playwright_fallback: bool = False,
        storage_state_path: Optional[str | Path] = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.allow_playwright_fallback = allow_playwright_fallback
        self.storage_state_path = Path(storage_state_path) if storage_state_path else None

    def _cache_file(self, file_id: str) -> Path:
        safe_id = "".join(ch for ch in file_id if ch.isalnum() or ch in "-_")
        return self.cache_dir / f"{safe_id}.png"

    def get_cached(self, file_id: str) -> Optional[ImageFetchResult]:
        path = self._cache_file(file_id)
        if not path.exists():
            return None
        data = path.read_bytes()
        fmt = detect_image_format(data)
        if not fmt:
            return None
        return ImageFetchResult(
            file_id=file_id,
            status="cached",
            image_bytes=data,
            content_type=f"image/{fmt}",
            sha256=hashlib.sha256(data).hexdigest(),
            drive_url=build_drive_thumbnail_url(file_id),
            cache_path=str(path),
        )

    def fetch(self, file_id: str, *, force_refresh: bool = True, persist_cache: bool = False) -> ImageFetchResult:
        """Fetch Nutrition Facts image live from Google Drive by default (cache opt-in)."""
        drive_url = build_drive_thumbnail_url(file_id)
        if not force_refresh:
            cached = self.get_cached(file_id)
            if cached:
                return cached

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            ),
            "Accept": "image/png,image/webp,image/*;q=0.8,*/*;q=0.5",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        try:
            with httpx.Client(follow_redirects=True, timeout=self.timeout, headers=headers) as client:
                resp = client.get(drive_url)
                final_url = str(resp.url)
                content_type = resp.headers.get("content-type", "")
                data = resp.content

                if resp.status_code in (401, 403) or looks_like_auth_wall(data, content_type, final_url):
                    if self.allow_playwright_fallback:
                        return self._fetch_via_playwright(file_id, drive_url)
                    return ImageFetchResult(
                        file_id=file_id,
                        status="needs_auth",
                        content_type=content_type,
                        drive_url=drive_url,
                        detail="Google Drive returned an auth/login response instead of image bytes.",
                    )

                if resp.status_code >= 400:
                    return ImageFetchResult(
                        file_id=file_id,
                        status="error",
                        content_type=content_type,
                        drive_url=drive_url,
                        detail=f"HTTP {resp.status_code} fetching Drive image",
                    )

                fmt = detect_image_format(data)
                if not fmt:
                    return ImageFetchResult(
                        file_id=file_id,
                        status="needs_auth",
                        content_type=content_type,
                        drive_url=drive_url,
                        detail="Response did not contain valid PNG/JPEG/WEBP magic bytes.",
                    )

                cache_path: Optional[str] = None
                if persist_cache:
                    path = self._cache_file(file_id)
                    path.write_bytes(data)
                    cache_path = str(path)
                return ImageFetchResult(
                    file_id=file_id,
                    status="ok",
                    image_bytes=data,
                    content_type=f"image/{fmt}",
                    sha256=hashlib.sha256(data).hexdigest(),
                    drive_url=drive_url,
                    cache_path=cache_path,
                )
        except Exception as exc:  # noqa: BLE001
            return ImageFetchResult(
                file_id=file_id,
                status="error",
                drive_url=drive_url,
                detail=str(exc),
            )

    def _fetch_via_playwright(self, file_id: str, drive_url: str) -> ImageFetchResult:
        """Optional fallback using a saved Playwright browser session."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return ImageFetchResult(
                file_id=file_id,
                status="needs_auth",
                drive_url=drive_url,
                detail="Playwright is not installed for authenticated fallback.",
            )

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context_kwargs: dict[str, object] = {}
                if self.storage_state_path and self.storage_state_path.exists():
                    context_kwargs["storage_state"] = str(self.storage_state_path)
                context = browser.new_context(**context_kwargs)
                resp = context.request.get(drive_url, timeout=int(self.timeout * 1000))
                data = resp.body()
                content_type = resp.headers.get("content-type", "")
                final_url = resp.url
                browser.close()
        except Exception as exc:  # noqa: BLE001
            return ImageFetchResult(
                file_id=file_id,
                status="error",
                drive_url=drive_url,
                detail=f"Playwright fallback failed: {exc}",
            )

        fmt = detect_image_format(data)
        if not fmt or looks_like_auth_wall(data, content_type, final_url):
            return ImageFetchResult(
                file_id=file_id,
                status="needs_auth",
                drive_url=drive_url,
                detail="Playwright fallback also received non-image/auth response.",
            )

        cache_path = self._cache_file(file_id)
        cache_path.write_bytes(data)
        return ImageFetchResult(
            file_id=file_id,
            status="ok",
            image_bytes=data,
            content_type=f"image/{fmt}",
            sha256=hashlib.sha256(data).hexdigest(),
            drive_url=drive_url,
            cache_path=str(cache_path),
        )
