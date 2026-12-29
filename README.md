# Radish Macro Snap — Daily Menu Pipeline & Meal Photo PWA

An installable mobile web app (PWA) + automated Python pipeline built from [`radish_automation_handoff.md`](radish_automation_handoff.md).

Snap a photo of your Radish cafeteria meal at work to identify dishes, match against today's CZI menu & Nutrition Facts PNGs when available, adjust portions, and copy clean macros straight into **Google Health** (Google Fit, Fitbit, or Health Connect).

## Quick Start (One Command)

```powershell
# Optional: set your Gemini API key for server-side vision parsing
$env:GEMINI_API_KEY="YOUR_KEY"

# Start the API + mobile PWA (http://localhost:8000)
python -m src.service serve --host 0.0.0.0 --port 8000
```

CLI commands matching the handoff spec:

```powershell
# Refresh today's menu + nutrition map LIVE -> output/today.json
python -m src.service refresh

# Optional: opt in to local cache only when you want to avoid re-parsing unchanged PNGs
python -m src.service refresh --use-cache

# Lookup LIVE macros for a dish or station slot
python -m src.service get "BBQ Pulled Pork Sandwich"
python -m src.service get OMNIVORE

# Sync seasonal dish Drive file IDs from /nutritional-info
python -m src.refresh_map --print-snippet   # copy-paste into browser DevTools
python -m src.refresh_map --headed          # or run via Playwright
```

## Using It on Your Phone at Work

You have two options:

### Option A: GitHub Pages (Recommended — zero desktop, auto-refreshes at 8:00 AM PST)
1. Enable **Settings → Pages → Build and deployment → Source → GitHub Actions**.
2. Add `GEMINI_API_KEY` under **Settings → Secrets and variables → Actions → New repository secret** (never committed to code!).
3. Every push to `main` (and **Mon–Fri at 8:00 AM PST / `16:00 UTC`**) runs:
   - `python -m src.secret_check .` (blocks any leaked API keys/tokens before building)
   - unit tests (`python -m unittest discover -s tests -v`)
   - live menu & nutrition map refresh -> `_site/output/today.json`
   - `python -m src.secret_check _site` (double-checks the built site before deploying!)
   - automatic GitHub Pages deploy
4. Open your `https://<username>.github.io/<repo>/` URL on your **Pixel 10 (Chrome)** → **⋮ → Add to Home screen / Install app**.
5. Inside the app’s **Settings** tab, paste your Gemini API key once (stored only in your phone’s `localStorage`).

*Note: the repo includes a clean `Dockerfile` too if you ever want to run it on a container host later.*

### Option B: Local / Tunneled Python Backend
1. Run `python -m src.service serve --host 0.0.0.0 --port 8000`.
2. Access `http://<your-pc-ip>:8000` on the same Wi-Fi (or expose via Tailscale / Cloudflare Tunnel for office use).
3. The PWA auto-detects `/api/health` and switches to **Connected mode** (green dot), unlocking live menu refresh, Drive PNG proxying without CORS errors, and local disk caching.

## Logging Macros into Google Health
- **Tap any macro tile** (Calories, Protein, Total Carbs, Total Fat) to copy just the number for instant pasting into Google Fit / Fitbit / Health Connect.
- Expand **More Nutrition Facts** for saturated fat, trans fat, cholesterol, sodium, fiber, sugars, added sugars, and allergens.
- Use **Log to Today** to track multiple meals and **Download CSV / JSON** from the **Log** tab.
- **Live-first (no stale menus):** `/api/today`, `/api/macros`, `/api/catalog`, `/api/image/{id}`, and `POST /api/analyze-meal` all fetch fresh data from `myradish.com` / Google Drive with `Cache-Control: no-store`. The service worker never caches JSON menus or nutrition maps; caching is strictly opt-in (`--use-cache` / `?use_cache=true`).
- **Source badges:** Every item clearly shows **Official Label** (parsed live from Drive PNG), **Cached Label** (only when opted into cache), or **Photo Estimate** (when a dish is unmapped or Drive returns `needs_auth`).

## iOS Shortcut / Webhook Integration
- **Trigger refresh:** `POST https://<your-server>/api/refresh`
- **Get today's full menu + macros:** `GET https://<your-server>/api/today`
- **Lookup a dish or station:** `GET https://<your-server>/api/macros?q=OMNIVORE`
- **Static artifact URL:** `output/today.json` (raw GitHub URL or GitHub Pages URL)

## Running Tests

```powershell
python -m unittest discover -s tests -v
```

## Project Layout
```
data/radish_nutrition_map.json   # 476 dish_name -> Google Drive file_id mappings
src/schemas.py                   # Strict Pydantic NutritionFacts & DailyMenuOutput schemas
src/matcher.py                   # Normalization + exact/normalized/fuzzy/ambiguous matching
src/menu_fetcher.py              # Parses https://www.myradish.com/czi-menu
src/image_fetcher.py             # Drive PNG fetch, magic-byte check, auth-wall & Playwright fallback
src/macro_parser.py              # Gemini Vision + RapidOCR fallback + file_id/SHA256 cache
src/meal_analyzer.py             # Meal photo -> Radish menu match + visual portion estimate
src/refresh_map.py               # Playwright & DevTools snippet to sync seasonal dishes
src/service.py                   # CLI + FastAPI server hosting API & PWA
web/                             # Installable mobile PWA (Snap, Menu, Log, Settings)
tests/test_pipeline.py           # Unit tests for all pipeline guardrails
.github/workflows/radish_daily.yml
```
