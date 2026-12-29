"""Matches a user's meal photo against today's Radish menu + nutrition catalog via Gemini."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Optional

from .macro_parser import DEFAULT_GEMINI_MODEL, NutritionCache
from .matcher import DishMatcher
from .schemas import DailyMenuOutput, MealPhotoAnalysis, NutritionFacts, PhotoDetectedItem


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def sum_macros(items: list[PhotoDetectedItem]) -> NutritionFacts:
    """Aggregate scaled macros across all detected meal items."""
    fields = (
        "calories",
        "total_fat_g",
        "saturated_fat_g",
        "trans_fat_g",
        "cholesterol_mg",
        "sodium_mg",
        "total_carbs_g",
        "fiber_g",
        "sugars_g",
        "added_sugars_g",
        "protein_g",
    )
    totals: dict[str, object] = {}
    for field in fields:
        vals = [
            getattr(item.macros, field)
            for item in items
            if getattr(item.macros, field) is not None
        ]
        totals[field] = round(sum(float(v) for v in vals), 1) if vals else None
    allergens: list[str] = []
    for item in items:
        for allergen in item.macros.allergens:
            if allergen not in allergens:
                allergens.append(allergen)
    totals["allergens"] = allergens
    return NutritionFacts.model_validate(totals)


def analyze_meal_photo(
    image_bytes: bytes,
    *,
    mime_type: str = "image/jpeg",
    matcher: Optional[DishMatcher] = None,
    today_menu: Optional[DailyMenuOutput] = None,
    cache: Optional[NutritionCache] = None,
    api_key: Optional[str] = None,
    model: str = DEFAULT_GEMINI_MODEL,
) -> MealPhotoAnalysis:
    """Identify dishes on a lunch plate photo and resolve official Radish macros when available."""
    from google import genai
    from google.genai import types

    key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise ValueError("Missing GEMINI_API_KEY. Set it in your environment or in app Settings.")

    menu_lines: list[str] = []
    menu_lookup: dict[str, object] = {}
    if today_menu and today_menu.items:
        for item in today_menu.items:
            tag = f" [{item.station}]" if item.station else ""
            menu_lines.append(f"- {item.dish_name}{tag}")
            menu_lookup[item.dish_name.lower()] = item

    catalog_names: list[str] = []
    if matcher:
        # Include concise subset of Radish dish names if today's menu is empty
        if not menu_lines:
            catalog_names = sorted(matcher.nutrition_map.keys())[:250]

    context_block = ""
    if menu_lines:
        context_block = "Today's Radish CZI Lunch Menu:\n" + "\n".join(menu_lines[:80])
    elif catalog_names:
        context_block = "Known Radish dish names (subset):\n" + ", ".join(catalog_names)

    prompt = f"""You are a precise nutrition assistant helping a CZI employee log their Radish cafeteria lunch into Google Health.
Inspect this meal photo and break down every visible food component (entree, sides, rice/grains, salad, dressing/sauce, bread).

{context_block}

Return ONLY a JSON object with this exact schema:
{{
  "meal_title": string (short friendly title, e.g. "Mojo Chicken Bowl"),
  "notes": string (brief portion/uncertainty note),
  "items": [
    {{
      "name": string (best dish name),
      "matched_menu_dish": string | null (exact name from Today's Menu / Known Radish dish names if clearly matching, else null),
      "estimated_portion_multiplier": number (relative to 1 standard cafeteria serving, e.g. 0.5, 1.0, 1.5),
      "portion_note": string (e.g. "~1 cup", "1 sandwich", "half scoop"),
      "confidence": number (0.0 to 1.0),
      "estimated_macros": {{
        "serving_size": string | null,
        "calories": number,
        "total_fat_g": number,
        "saturated_fat_g": number | null,
        "trans_fat_g": number | null,
        "cholesterol_mg": number | null,
        "sodium_mg": number | null,
        "total_carbs_g": number,
        "fiber_g": number | null,
        "sugars_g": number | null,
        "added_sugars_g": number | null,
        "protein_g": number,
        "allergens": string[]
      }}
    }}
  ]
}}
Keep estimates realistic for cafeteria portions and never fabricate official label claims."""

    client = genai.Client(api_key=key)
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    raw = _strip_json_fences(response.text or "")
    parsed = json.loads(raw)

    detected_items: list[PhotoDetectedItem] = []
    for entry in parsed.get("items", []):
        name = str(entry.get("name") or "Unknown item").strip()
        menu_dish_hint = entry.get("matched_menu_dish")
        multiplier = float(entry.get("estimated_portion_multiplier") or 1.0)
        multiplier = max(0.1, min(5.0, multiplier))
        est_macros = NutritionFacts.model_validate(entry.get("estimated_macros") or {})

        # Prefer official parsed macros from today's menu or nutrition cache
        resolved_macros = est_macros
        source = "photo_estimate"
        status = "estimated_from_photo"
        matched_map_dish: Optional[str] = None
        matched_menu_dish: Optional[str] = None
        file_id: Optional[str] = None
        match_conf = "none"

        query_name = str(menu_dish_hint).strip() if menu_dish_hint else name
        if query_name.lower() in menu_lookup:
            m_item = menu_lookup[query_name.lower()]
            matched_menu_dish = m_item.dish_name
            matched_map_dish = m_item.matched_name
            file_id = m_item.file_id
            match_conf = m_item.match_confidence
            if m_item.macros is not None:
                resolved_macros = m_item.macros.scale(multiplier)
                source = "radish_label"
                status = "ok"

        if source == "photo_estimate" and matcher is not None:
            m_res = matcher.match(query_name)
            if m_res.file_id and m_res.confidence in {"exact", "normalized", "fuzzy"}:
                matched_map_dish = m_res.matched_name
                file_id = m_res.file_id
                match_conf = m_res.confidence
                if cache:
                    cached = cache.get(m_res.file_id)
                    if cached and isinstance(cached.get("macros"), dict):
                        resolved_macros = NutritionFacts.model_validate(cached["macros"]).scale(multiplier)
                        source = "radish_cached"
                        status = "cached"

        detected_items.append(
            PhotoDetectedItem(
                name=name,
                estimated_portion_multiplier=round(multiplier, 2),
                portion_note=entry.get("portion_note"),
                confidence=round(float(entry.get("confidence") or 0.6), 2),
                matched_menu_dish=matched_menu_dish,
                matched_map_dish=matched_map_dish,
                file_id=file_id,
                match_confidence=match_conf,
                source=source,
                status=status,
                macros=resolved_macros,
            )
        )

    return MealPhotoAnalysis(
        meal_title=str(parsed.get("meal_title") or "Work Lunch").strip(),
        analyzed_at=datetime.now(timezone.utc).isoformat(),
        model=model,
        menu_date=today_menu.date if today_menu else None,
        notes=parsed.get("notes"),
        items=detected_items,
        totals=sum_macros(detected_items),
    )
