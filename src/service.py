"""CLI + FastAPI HTTP service & PWA host for the Radish Nutrition Macro app.

Live-first by default: menu entries, Drive file-ID maps, and Nutrition Facts PNGs
are fetched fresh from myradish.com / Google Drive rather than relying on stale
local caches. Caching is strictly opt-in (`use_cache=True` / `--use-cache`).
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .image_fetcher import DriveImageFetcher, build_drive_thumbnail_url
from .macro_parser import DEFAULT_GEMINI_MODEL, MacroParser, NutritionCache
from .matcher import DishMatcher
from .meal_analyzer import analyze_meal_photo
from .menu_fetcher import MENU_URL, ParsedMenu, fetch_today_menu
from .refresh_map import fetch_live_nutrition_map
from .schemas import DailyMenuOutput, MenuItemMacros


ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_MAP_PATH = ROOT_DIR / "data" / "radish_nutrition_map.json"
LEGACY_MAP_PATH = ROOT_DIR / "radish_nutritrion_map.json"
CACHE_PATH = ROOT_DIR / "data" / "nutrition_cache.json"
IMAGE_CACHE_DIR = ROOT_DIR / "data" / "images"
OUTPUT_TODAY_PATH = ROOT_DIR / "output" / "today.json"
WEB_DIR = ROOT_DIR / "web"
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def resolve_map_path(map_path: Optional[Path] = None) -> Path:
    if map_path and map_path.exists():
        return map_path
    if DATA_MAP_PATH.exists():
        return DATA_MAP_PATH
    if LEGACY_MAP_PATH.exists():
        return LEGACY_MAP_PATH
    raise FileNotFoundError(
        f"Nutrition map not found at {DATA_MAP_PATH} or {LEGACY_MAP_PATH}."
    )


def get_matcher(
    *,
    map_path: Optional[Path] = None,
    live_map: bool = True,
    allow_playwright_fallback: bool = False,
) -> tuple[DishMatcher, str, Optional[str]]:
    """Return (matcher, map_source, warning). Fetches /nutritional-info live by default."""
    if map_path is not None:
        return DishMatcher.from_json(map_path), "override", None

    if live_map:
        try:
            fresh_map = fetch_live_nutrition_map(
                allow_playwright_fallback=allow_playwright_fallback
            )
            if fresh_map:
                return DishMatcher(fresh_map), "live", None
        except Exception as exc:  # noqa: BLE001
            warning = (
                f"Live /nutritional-info refresh failed ({exc}); "
                "using seed map as fallback."
            )
            fallback = resolve_map_path()
            return DishMatcher.from_json(fallback), "seed_fallback", warning

    return DishMatcher.from_json(resolve_map_path()), "seed_fallback", None


def _summarize_items(items: list[MenuItemMacros]) -> dict[str, int]:
    counts: dict[str, int] = {
        "total": len(items),
        "parsed": 0,
        "cached": 0,
        "needs_auth": 0,
        "unmapped_dish": 0,
        "ambiguous_match": 0,
        "parse_error": 0,
    }
    for item in items:
        if item.status == "ok":
            counts["parsed"] += 1
        elif item.status == "cached":
            counts["cached"] += 1
        elif item.status in counts:
            counts[item.status] += 1
    return counts


def refresh_today(
    *,
    map_path: Optional[Path] = None,
    output_path: Optional[Path] = OUTPUT_TODAY_PATH,
    cache_path: Path = CACHE_PATH,
    image_cache_dir: Path = IMAGE_CACHE_DIR,
    gemini_api_key: Optional[str] = None,
    allow_ocr_fallback: bool = True,
    allow_playwright_fallback: bool = False,
    live_map: bool = True,
    use_cache: bool = False,
    force_refresh: Optional[bool] = None,
    menu_override: Optional[ParsedMenu] = None,
) -> DailyMenuOutput:
    """Fetch today's menu + nutrition map live, parse Nutrition Facts PNGs, and optionally write output/today.json."""
    if force_refresh is not None:
        use_cache = not force_refresh

    matcher, map_source, map_warning = get_matcher(
        map_path=map_path,
        live_map=live_map and map_path is None,
        allow_playwright_fallback=allow_playwright_fallback,
    )
    cache = NutritionCache(cache_path) if use_cache else None
    img_fetcher = DriveImageFetcher(
        cache_dir=image_cache_dir,
        allow_playwright_fallback=allow_playwright_fallback,
    )
    parser = MacroParser(
        cache=cache,
        gemini_api_key=gemini_api_key,
        allow_ocr_fallback=allow_ocr_fallback,
    )

    now_utc = datetime.now(timezone.utc).isoformat()
    today_str = datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d")

    try:
        menu = (
            menu_override
            if menu_override is not None
            else fetch_today_menu(allow_playwright_fallback=allow_playwright_fallback)
        )
    except Exception as exc:  # noqa: BLE001
        out = DailyMenuOutput(
            date=today_str,
            source_url=MENU_URL,
            generated_at=now_utc,
            status="error",
            data_source="live",
            map_source=map_source,
            warning=map_warning,
            error=f"Failed to fetch /czi-menu: {exc}",
            summary=_summarize_items([]),
            items=[],
        )
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(out.model_dump_json(indent=2), encoding="utf-8")
        return out

    items: list[MenuItemMacros] = []
    for dish in menu.items:
        match = matcher.match(dish.dish_name)
        entry = MenuItemMacros(
            slot=dish.slot,
            station=dish.station,
            dish_name=dish.dish_name,
            raw_label=dish.raw_label,
            description=dish.description,
            dietary_tags=dish.dietary_tags,
            matched_name=match.matched_name,
            file_id=match.file_id,
            drive_url=build_drive_thumbnail_url(match.file_id) if match.file_id else None,
            match_confidence=match.confidence,
            match_score=match.score,
            candidates=match.candidates,
        )

        if match.confidence == "ambiguous":
            entry.status = "ambiguous_match"
            entry.status_detail = "Multiple close matches found; refusing to guess macros."
            items.append(entry)
            continue

        if not match.file_id:
            entry.status = "unmapped_dish"
            entry.status_detail = "No matching entry on Radish /nutritional-info."
            items.append(entry)
            continue

        # Only use disk cache when caller explicitly opts in (`use_cache=True`)
        if use_cache and cache is not None:
            cached = cache.get(match.file_id)
            if cached and isinstance(cached.get("macros"), dict):
                macros, source, _hit = parser.parse(
                    match.file_id, dish_name=dish.dish_name, use_cache=True
                )
                entry.macros = macros
                entry.parser_source = source
                entry.image_sha256 = str(cached.get("image_sha256") or "") or None
                entry.status = "cached"
                entry.status_detail = "Loaded from opt-in local nutrition cache."
                items.append(entry)
                continue

        img_res = img_fetcher.fetch(
            match.file_id,
            force_refresh=not use_cache,
            persist_cache=use_cache,
        )
        if img_res.status == "needs_auth":
            entry.status = "needs_auth"
            entry.status_detail = img_res.detail
            items.append(entry)
            continue
        if img_res.status == "error" or not img_res.image_bytes:
            entry.status = "parse_error"
            entry.status_detail = img_res.detail or "Failed to fetch Nutrition Facts image."
            items.append(entry)
            continue

        entry.image_sha256 = img_res.sha256
        try:
            macros, source, cache_hit = parser.parse(
                match.file_id,
                img_res.image_bytes,
                mime_type=img_res.content_type or "image/png",
                dish_name=dish.dish_name,
                image_sha256=img_res.sha256,
                use_cache=use_cache,
            )
            entry.macros = macros
            entry.parser_source = source
            entry.status = "cached" if cache_hit else "ok"
            entry.status_detail = (
                "Loaded from opt-in cache." if cache_hit else "Parsed live from Drive PNG."
            )
        except Exception as exc:  # noqa: BLE001
            entry.status = "parse_error"
            entry.status_detail = f"Macro extraction failed: {exc}"

        items.append(entry)

    summary = _summarize_items(items)
    if not items:
        overall = "empty"
    elif summary["parsed"] + summary["cached"] == len(items):
        overall = "ok"
    else:
        overall = "partial"

    output = DailyMenuOutput(
        date=menu.date,
        lunch_window=menu.lunch_window,
        source_url=menu.source_url,
        generated_at=now_utc,
        status=overall,
        data_source="cache" if use_cache else "live",
        map_source=map_source,
        warning=map_warning,
        summary=summary,
        items=items,
    )
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output.model_dump_json(indent=2), encoding="utf-8")
    return output


def load_today(output_path: Path = OUTPUT_TODAY_PATH) -> Optional[DailyMenuOutput]:
    if not output_path.exists():
        return None
    try:
        return DailyMenuOutput.model_validate_json(output_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def get_macros(
    dish_or_slot: str,
    *,
    fetch_if_missing: bool = True,
    live_map: bool = True,
    use_cache: bool = False,
    gemini_api_key: Optional[str] = None,
) -> dict[str, object]:
    """Agent/shortcut helper: always resolves against live menu & fresh Drive PNG by default."""
    query = (dish_or_slot or "").strip()
    if not query:
        return {"status": "error", "detail": "Empty query."}

    today = refresh_today(
        output_path=None,
        gemini_api_key=gemini_api_key,
        live_map=live_map,
        use_cache=use_cache,
    ) if not use_cache else (load_today() or None)

    if today and today.items:
        slot_hits = [
            item.model_dump()
            for item in today.items
            if item.slot.lower() == query.lower() or item.station.lower() == query.lower()
        ]
        if slot_hits:
            return {
                "status": "ok",
                "type": "slot",
                "date": today.date,
                "data_source": today.data_source,
                "map_source": today.map_source,
                "warning": today.warning,
                "items": slot_hits,
            }

        dish_hits = [
            item.model_dump()
            for item in today.items
            if query.lower() in item.dish_name.lower()
        ]
        if dish_hits:
            return {
                "status": "ok",
                "type": "today_dish",
                "date": today.date,
                "data_source": today.data_source,
                "map_source": today.map_source,
                "warning": today.warning,
                "items": dish_hits,
            }

    matcher, map_source, map_warning = get_matcher(live_map=live_map)
    match = matcher.match(query)
    if match.confidence == "ambiguous":
        return {"status": "ambiguous_match", "map_source": map_source, "match": match.model_dump()}
    if not match.file_id:
        return {"status": "unmapped_dish", "map_source": map_source, "match": match.model_dump()}

    cache = NutritionCache(CACHE_PATH) if use_cache else None
    if use_cache and cache:
        cached = cache.get(match.file_id)
        if cached and isinstance(cached.get("macros"), dict):
            return {
                "status": "cached",
                "map_source": map_source,
                "warning": map_warning,
                "matched_name": match.matched_name,
                "file_id": match.file_id,
                "drive_url": build_drive_thumbnail_url(match.file_id),
                "match_confidence": match.confidence,
                "macros": cached["macros"],
                "parser_source": cached.get("source"),
            }

    if not fetch_if_missing:
        return {
            "status": "uncached",
            "map_source": map_source,
            "warning": map_warning,
            "matched_name": match.matched_name,
            "file_id": match.file_id,
            "drive_url": build_drive_thumbnail_url(match.file_id),
            "match_confidence": match.confidence,
        }

    fetcher = DriveImageFetcher(IMAGE_CACHE_DIR)
    img_res = fetcher.fetch(match.file_id, force_refresh=not use_cache, persist_cache=use_cache)
    if img_res.status not in ("ok", "cached") or not img_res.image_bytes:
        return {
            "status": img_res.status,
            "map_source": map_source,
            "warning": map_warning,
            "matched_name": match.matched_name,
            "file_id": match.file_id,
            "drive_url": img_res.drive_url,
            "detail": img_res.detail,
        }

    parser = MacroParser(cache=cache, gemini_api_key=gemini_api_key)
    try:
        macros, source, cache_hit = parser.parse(
            match.file_id,
            img_res.image_bytes,
            mime_type=img_res.content_type or "image/png",
            dish_name=match.matched_name,
            image_sha256=img_res.sha256,
            use_cache=use_cache,
        )
        return {
            "status": "cached" if cache_hit else "ok",
            "map_source": map_source,
            "warning": map_warning,
            "matched_name": match.matched_name,
            "file_id": match.file_id,
            "drive_url": img_res.drive_url,
            "match_confidence": match.confidence,
            "macros": macros.model_dump(),
            "parser_source": source,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "parse_error",
            "map_source": map_source,
            "warning": map_warning,
            "matched_name": match.matched_name,
            "file_id": match.file_id,
            "drive_url": img_res.drive_url,
            "detail": str(exc),
        }


def _no_cache_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"


def create_app() -> FastAPI:
    app = FastAPI(title="Radish Meal Macro Tracker (Live-First)", version="1.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    def api_health(response: Response) -> dict[str, object]:
        _no_cache_headers(response)
        matcher, map_source, map_warning = get_matcher(live_map=False)
        return {
            "ok": True,
            "mode": "live-first",
            "catalog_seed_count": len(matcher.nutrition_map),
            "map_source_default": "live",
            "warning": map_warning,
            "has_server_gemini_key": bool(
                os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            ),
            "has_today_json": OUTPUT_TODAY_PATH.exists(),
        }

    @app.get("/api/today")
    def api_today(
        response: Response,
        cached_only: bool = Query(default=False),
        use_cache: bool = Query(default=False),
        x_gemini_key: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        _no_cache_headers(response)
        if cached_only:
            today = load_today()
            if today:
                return today.model_dump()
        out = refresh_today(
            output_path=None,
            gemini_api_key=x_gemini_key,
            live_map=True,
            use_cache=use_cache,
        )
        return out.model_dump()

    @app.post("/api/refresh")
    def api_refresh(
        response: Response,
        use_cache: bool = Query(default=False),
        persist: bool = Query(default=True),
        x_gemini_key: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        _no_cache_headers(response)
        out = refresh_today(
            output_path=OUTPUT_TODAY_PATH if persist else None,
            gemini_api_key=x_gemini_key,
            live_map=True,
            use_cache=use_cache,
        )
        return out.model_dump()

    @app.get("/api/macros")
    def api_macros(
        response: Response,
        q: str = Query(..., min_length=1),
        fetch: bool = Query(default=True),
        use_cache: bool = Query(default=False),
        x_gemini_key: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        _no_cache_headers(response)
        return get_macros(
            q,
            fetch_if_missing=fetch,
            live_map=True,
            use_cache=use_cache,
            gemini_api_key=x_gemini_key,
        )

    @app.get("/api/catalog")
    def api_catalog(
        response: Response,
        q: str = Query(default=""),
        limit: int = Query(default=30, ge=1, le=500),
        live: bool = Query(default=True),
    ) -> dict[str, object]:
        _no_cache_headers(response)
        matcher, map_source, map_warning = get_matcher(live_map=live)
        hits = matcher.search(q, limit=limit)
        for h in hits:
            fid = str(h["file_id"])
            h["drive_url"] = build_drive_thumbnail_url(fid)
        return {
            "query": q,
            "map_source": map_source,
            "warning": map_warning,
            "total_catalog": len(matcher.nutrition_map),
            "results": hits,
        }

    @app.get("/api/image/{file_id}")
    def api_image(
        file_id: str,
        response: Response,
        use_cache: bool = Query(default=False),
    ) -> Response:
        if not all(ch.isalnum() or ch in "-_" for ch in file_id) or len(file_id) < 10:
            raise HTTPException(status_code=400, detail="Invalid file_id")
        fetcher = DriveImageFetcher(IMAGE_CACHE_DIR)
        res = fetcher.fetch(file_id, force_refresh=not use_cache, persist_cache=use_cache)
        if res.status in ("ok", "cached") and res.image_bytes:
            return Response(
                content=res.image_bytes,
                media_type=res.content_type or "image/png",
                headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
            )
        raise HTTPException(
            status_code=401 if res.status == "needs_auth" else 502,
            detail=res.detail or "Unable to fetch Nutrition Facts image",
        )

    @app.post("/api/analyze-meal")
    async def api_analyze_meal(
        response: Response,
        file: UploadFile = File(...),
        model: str = Query(default=DEFAULT_GEMINI_MODEL),
        use_cache: bool = Query(default=False),
        x_gemini_key: Optional[str] = Header(default=None),
    ) -> dict[str, object]:
        _no_cache_headers(response)
        image_bytes = await file.read()
        if not image_bytes:
            raise HTTPException(status_code=400, detail="Empty image upload.")
        if len(image_bytes) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Image too large (max 15 MB).")
        mime = file.content_type or "image/jpeg"
        if not mime.startswith("image/"):
            mime = "image/jpeg"

        # Fetch live menu & live map at photo time so menu updates are picked up immediately
        matcher, _map_source, _map_warning = get_matcher(live_map=True)
        live_today = refresh_today(
            output_path=None,
            gemini_api_key=x_gemini_key,
            live_map=True,
            use_cache=use_cache,
        )
        cache = NutritionCache(CACHE_PATH) if use_cache else None
        try:
            analysis = analyze_meal_photo(
                image_bytes,
                mime_type=mime,
                matcher=matcher,
                today_menu=live_today,
                cache=cache,
                api_key=x_gemini_key,
                model=model,
            )
            return analysis.model_dump()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Meal photo analysis failed: {exc}") from exc

    # Serve seed map & latest snapshot with no-store headers (fallback for standalone hosting)
    @app.get("/data/radish_nutrition_map.json")
    def serve_map(response: Response) -> Response:
        matcher, map_source, map_warning = get_matcher(live_map=True)
        _no_cache_headers(response)
        response.headers["X-Map-Source"] = map_source
        if map_warning:
            response.headers["X-Map-Warning"] = map_warning[:200]
        return Response(
            content=json.dumps(matcher.nutrition_map, ensure_ascii=False),
            media_type="application/json",
            headers=dict(response.headers),
        )

    @app.get("/output/today.json")
    def serve_today_json(response: Response) -> Response:
        _no_cache_headers(response)
        if OUTPUT_TODAY_PATH.exists():
            return FileResponse(
                OUTPUT_TODAY_PATH,
                media_type="application/json",
                headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
            )
        return Response(
            content=json.dumps(api_today(response)),
            media_type="application/json",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )

    if WEB_DIR.exists():
        app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Radish Daily Menu & Macro Tracker (Live-First)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_refresh = sub.add_parser("refresh", help="Fetch live menu + map and write output/today.json")
    p_refresh.add_argument("--use-cache", action="store_true", help="Opt in to reusing cached Drive PNGs/macros")
    p_refresh.add_argument("--no-live-map", action="store_true", help="Use local seed map instead of fetching /nutritional-info")
    p_refresh.add_argument("--no-ocr", action="store_true", help="Disable RapidOCR fallback")
    p_refresh.add_argument("--playwright", action="store_true", help="Enable Playwright auth/JS fallback")

    p_get = sub.add_parser("get", help="Lookup live macros for a dish or slot")
    p_get.add_argument("query", help="Dish name or slot (e.g. OMNIVORE)")
    p_get.add_argument("--no-fetch", action="store_true", help="Do not download Drive PNGs")
    p_get.add_argument("--use-cache", action="store_true", help="Opt in to local macro cache")

    p_serve = sub.add_parser("serve", help="Run the live-first FastAPI server + mobile PWA")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")
    p_serve.add_argument("--reload", action="store_true", help="Enable auto-reload")

    args = parser.parse_args()
    if args.command == "refresh":
        result = refresh_today(
            use_cache=args.use_cache,
            live_map=not args.no_live_map,
            allow_ocr_fallback=not args.no_ocr,
            allow_playwright_fallback=args.playwright,
        )
        print(
            json.dumps(
                {
                    "date": result.date,
                    "status": result.status,
                    "data_source": result.data_source,
                    "map_source": result.map_source,
                    "warning": result.warning,
                    "summary": result.summary,
                },
                indent=2,
            )
        )
    elif args.command == "get":
        print(
            json.dumps(
                get_macros(
                    args.query,
                    fetch_if_missing=not args.no_fetch,
                    use_cache=args.use_cache,
                ),
                indent=2,
            )
        )
    elif args.command == "serve":
        import uvicorn

        uvicorn.run("src.service:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
