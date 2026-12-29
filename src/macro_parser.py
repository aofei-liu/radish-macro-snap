"""Nutrition Facts PNG extractor using Gemini Vision with RapidOCR fallback & caching."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .schemas import NutritionFacts


DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

EXTRACTION_PROMPT = """Extract the Nutrition Facts label from this image into strict JSON.
Return ONLY a JSON object with these exact keys (use null if not visible on the label):
{
  "serving_size": string | null,
  "calories": number | null,
  "total_fat_g": number | null,
  "saturated_fat_g": number | null,
  "trans_fat_g": number | null,
  "cholesterol_mg": number | null,
  "sodium_mg": number | null,
  "total_carbs_g": number | null,
  "fiber_g": number | null,
  "sugars_g": number | null,
  "added_sugars_g": number | null,
  "protein_g": number | null,
  "allergens": string[]
}
Be careful to read the numeric values (not % Daily Value). For "Includes Xg Added Sugars", put X in added_sugars_g.
List allergens in lowercase or title case if an "Allergens:" or "Contains:" line appears."""


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _parse_float_after_pattern(text: str, pattern: str) -> Optional[float]:
    match = re.search(pattern, text, flags=re.IGNORECASE)
    if not match:
        return None
    raw = match.group(1).replace(",", "").strip()
    try:
        return float(raw)
    except ValueError:
        return None


def parse_ocr_text_to_macros(text: str) -> NutritionFacts:
    """Best-effort regex parser for Nutrition Facts OCR text (fallback when Gemini key absent)."""
    flat = re.sub(r"\s+", " ", text).strip()

    serving_match = re.search(
        r"serving\s+size\s*[:\-]?\s*([A-Za-z0-9./()\s\-]{2,36}?)(?=\s*(?:amount|calories|$))",
        flat,
        flags=re.IGNORECASE,
    )
    allergen_match = re.search(
        r"(?:contains|allergens?)\s*[:\-]?\s*([A-Za-z,\s/&\-]{2,120})",
        flat,
        flags=re.IGNORECASE,
    )
    allergens: list[str] = []
    if allergen_match:
        raw_allergens = allergen_match.group(1).split(".")[0]
        allergens = [
            a.strip()
            for a in re.split(r"[,;/]", raw_allergens)
            if a.strip() and a.strip().lower() not in {"none", "n/a"}
        ]

    return NutritionFacts(
        serving_size=serving_match.group(1).strip() if serving_match else None,
        calories=_parse_float_after_pattern(flat, r"calories\s*[:\-]?\s*(\d{1,4}(?:\.\d+)?)"),
        total_fat_g=_parse_float_after_pattern(flat, r"total\s+fat\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        saturated_fat_g=_parse_float_after_pattern(flat, r"saturated\s+fat\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        trans_fat_g=_parse_float_after_pattern(flat, r"trans\s+fat\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        cholesterol_mg=_parse_float_after_pattern(flat, r"cholesterol\s*(\d{1,4}(?:\.\d+)?)\s*mg"),
        sodium_mg=_parse_float_after_pattern(flat, r"sodium\s*(\d{1,5}(?:\.\d+)?)\s*mg"),
        total_carbs_g=_parse_float_after_pattern(flat, r"total\s+carbohydrate[s]?\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        fiber_g=_parse_float_after_pattern(flat, r"(?:dietary\s+)?fiber\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        sugars_g=_parse_float_after_pattern(flat, r"(?<!added\s)total\s+sugars?\s*(\d{1,3}(?:\.\d+)?)\s*g")
        or _parse_float_after_pattern(flat, r"(?<!added\s)sugars?\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        added_sugars_g=_parse_float_after_pattern(flat, r"(?:includes\s*)?(\d{1,3}(?:\.\d+)?)\s*g\s*added\s+sugars?")
        or _parse_float_after_pattern(flat, r"added\s+sugars?\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        protein_g=_parse_float_after_pattern(flat, r"protein\s*(\d{1,3}(?:\.\d+)?)\s*g"),
        allergens=allergens,
    )


class NutritionCache:
    """JSON disk cache keyed by Google Drive file_id (plus image SHA256 verification)."""

    def __init__(self, path: str | Path = "data/nutrition_cache.json") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, dict[str, object]] = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._entries = data
            except json.JSONDecodeError:
                self._entries = {}

    def _save(self) -> None:
        self.path.write_text(json.dumps(self._entries, indent=2, sort_keys=True), encoding="utf-8")

    def get(self, file_id: str, *, image_sha256: Optional[str] = None) -> Optional[dict[str, object]]:
        entry = self._entries.get(file_id)
        if not entry:
            return None
        if image_sha256 and entry.get("image_sha256") and entry["image_sha256"] != image_sha256:
            return None
        return entry

    def set(
        self,
        file_id: str,
        macros: NutritionFacts,
        *,
        dish_name: Optional[str] = None,
        image_sha256: Optional[str] = None,
        source: str = "gemini",
    ) -> None:
        self._entries[file_id] = {
            "dish_name": dish_name,
            "image_sha256": image_sha256,
            "source": source,
            "parsed_at": datetime.now(timezone.utc).isoformat(),
            "macros": macros.model_dump(),
        }
        self._save()


def extract_with_gemini(
    image_bytes: bytes,
    *,
    mime_type: str = "image/png",
    api_key: Optional[str] = None,
    model: str = DEFAULT_GEMINI_MODEL,
) -> NutritionFacts:
    """Parse a Nutrition Facts PNG using Google GenAI (Gemini Vision)."""
    from google import genai
    from google.genai import types

    key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise ValueError("Missing GEMINI_API_KEY environment variable.")

    client = genai.Client(api_key=key)
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
            EXTRACTION_PROMPT,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.0,
        ),
    )
    raw = _strip_json_fences(response.text or "")
    parsed = json.loads(raw)
    return NutritionFacts.model_validate(parsed)


def extract_with_rapidocr(image_bytes: bytes) -> NutritionFacts:
    """Local OCR fallback using rapidocr-onnxruntime."""
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()
    result, _ = engine(image_bytes)
    if not result:
        raise ValueError("RapidOCR did not detect any text in image.")
    lines = [row[1] for row in result if len(row) >= 2 and isinstance(row[1], str)]
    return parse_ocr_text_to_macros("\n".join(lines))


class MacroParser:
    """Extracts and caches structured NutritionFacts from label images."""

    def __init__(
        self,
        cache: Optional[NutritionCache] = None,
        *,
        gemini_api_key: Optional[str] = None,
        model: str = DEFAULT_GEMINI_MODEL,
        vision_fn: Optional[Callable[[bytes, str], NutritionFacts]] = None,
        allow_ocr_fallback: bool = True,
    ) -> None:
        self.cache = cache or NutritionCache()
        self.gemini_api_key = gemini_api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        self.model = model
        self.vision_fn = vision_fn
        self.allow_ocr_fallback = allow_ocr_fallback
        self.vision_call_count = 0

    def parse(
        self,
        file_id: str,
        image_bytes: Optional[bytes] = None,
        *,
        mime_type: str = "image/png",
        dish_name: Optional[str] = None,
        image_sha256: Optional[str] = None,
        use_cache: bool = False,
        force_refresh: Optional[bool] = None,
    ) -> tuple[NutritionFacts, str, bool]:
        """Return (macros, source_label, cache_hit).

        Live-first by default (`use_cache=False`) so updated Nutrition Facts PNGs
        are always re-parsed instead of serving stale cached values.
        """
        if force_refresh is not None:
            use_cache = not force_refresh
        sha = image_sha256 or (hashlib.sha256(image_bytes).hexdigest() if image_bytes else None)
        if use_cache:
            cached = self.cache.get(file_id, image_sha256=sha)
            if cached and isinstance(cached.get("macros"), dict):
                return (
                    NutritionFacts.model_validate(cached["macros"]),
                    str(cached.get("source", "cache")),
                    True,
                )

        if not image_bytes:
            raise ValueError(f"No image bytes provided for file_id={file_id}")

        # 1. Injected parser (tests) or Gemini Vision
        if self.vision_fn is not None:
            self.vision_call_count += 1
            macros = self.vision_fn(image_bytes, mime_type)
            source = "custom_vision"
        elif self.gemini_api_key:
            self.vision_call_count += 1
            macros = extract_with_gemini(
                image_bytes,
                mime_type=mime_type,
                api_key=self.gemini_api_key,
                model=self.model,
            )
            source = f"gemini:{self.model}"
        elif self.allow_ocr_fallback:
            macros = extract_with_rapidocr(image_bytes)
            source = "rapidocr"
        else:
            raise RuntimeError("No GEMINI_API_KEY configured and OCR fallback disabled.")

        if use_cache:
            self.cache.set(
                file_id,
                macros,
                dish_name=dish_name,
                image_sha256=sha,
                source=source,
            )
        return macros, source, False
