"""Strict schemas and validation helpers for Radish nutrition data."""

from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator


ItemStatus = Literal[
    "ok",
    "cached",
    "needs_auth",
    "unmapped_dish",
    "ambiguous_match",
    "parse_error",
    "estimated_from_photo",
]

MatchConfidence = Literal["exact", "normalized", "fuzzy", "none", "ambiguous"]


class NutritionFacts(BaseModel):
    """Structured Nutrition Facts schema matching the Radish handoff spec."""

    serving_size: Optional[str] = None
    calories: Optional[float] = Field(default=None, ge=0, le=5000)
    total_fat_g: Optional[float] = Field(default=None, ge=0, le=500)
    saturated_fat_g: Optional[float] = Field(default=None, ge=0, le=300)
    trans_fat_g: Optional[float] = Field(default=None, ge=0, le=100)
    cholesterol_mg: Optional[float] = Field(default=None, ge=0, le=5000)
    sodium_mg: Optional[float] = Field(default=None, ge=0, le=15000)
    total_carbs_g: Optional[float] = Field(default=None, ge=0, le=1000)
    fiber_g: Optional[float] = Field(default=None, ge=0, le=200)
    sugars_g: Optional[float] = Field(default=None, ge=0, le=500)
    added_sugars_g: Optional[float] = Field(default=None, ge=0, le=500)
    protein_g: Optional[float] = Field(default=None, ge=0, le=400)
    allergens: list[str] = Field(default_factory=list)

    @field_validator("allergens", mode="before")
    @classmethod
    def _coerce_allergens(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            parts = [p.strip() for p in value.replace(";", ",").split(",")]
            return [p for p in parts if p and p.lower() not in {"none", "n/a"}]
        if isinstance(value, list):
            return [str(v).strip() for v in value if str(v).strip()]
        return []

    def scale(self, factor: float) -> "NutritionFacts":
        """Return a new NutritionFacts scaled by a positive portion multiplier."""
        def _s(v: Optional[float]) -> Optional[float]:
            return None if v is None else round(v * factor, 1)

        return NutritionFacts(
            serving_size=self.serving_size,
            calories=_s(self.calories),
            total_fat_g=_s(self.total_fat_g),
            saturated_fat_g=_s(self.saturated_fat_g),
            trans_fat_g=_s(self.trans_fat_g),
            cholesterol_mg=_s(self.cholesterol_mg),
            sodium_mg=_s(self.sodium_mg),
            total_carbs_g=_s(self.total_carbs_g),
            fiber_g=_s(self.fiber_g),
            sugars_g=_s(self.sugars_g),
            added_sugars_g=_s(self.added_sugars_g),
            protein_g=_s(self.protein_g),
            allergens=list(self.allergens),
        )


class MatchResult(BaseModel):
    """Result of resolving a dish name against radish_nutrition_map.json."""

    query: str
    matched_name: Optional[str] = None
    file_id: Optional[str] = None
    confidence: MatchConfidence = "none"
    score: float = 0.0
    candidates: list[dict[str, object]] = Field(default_factory=list)


class MenuItemMacros(BaseModel):
    """A single menu dish with its match status, source, and nutrition facts."""

    slot: str = "LUNCH"
    station: str = ""
    dish_name: str
    raw_label: Optional[str] = None
    description: Optional[str] = None
    dietary_tags: list[str] = Field(default_factory=list)
    matched_name: Optional[str] = None
    file_id: Optional[str] = None
    drive_url: Optional[str] = None
    match_confidence: MatchConfidence = "none"
    match_score: float = 0.0
    status: ItemStatus = "unmapped_dish"
    status_detail: Optional[str] = None
    parser_source: Optional[str] = None
    image_sha256: Optional[str] = None
    macros: Optional[NutritionFacts] = None
    candidates: list[dict[str, object]] = Field(default_factory=list)


class DailyMenuOutput(BaseModel):
    """Top-level schema for output/today.json."""

    schema_version: str = "1.0"
    date: str
    lunch_window: str = "11:30 AM - 1:30 PM"
    source_url: str = "https://www.myradish.com/czi-menu"
    generated_at: str
    status: Literal["ok", "partial", "empty", "error"] = "ok"
    data_source: Literal["live", "seed_fallback", "cache"] = "live"
    map_source: Literal["live", "seed_fallback", "override"] = "live"
    warning: Optional[str] = None
    error: Optional[str] = None
    summary: dict[str, int] = Field(default_factory=dict)
    items: list[MenuItemMacros] = Field(default_factory=list)


class PhotoDetectedItem(BaseModel):
    """A single food component detected in a user's meal photo."""

    name: str
    estimated_portion_multiplier: float = Field(default=1.0, ge=0.1, le=5.0)
    portion_note: Optional[str] = None
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    matched_menu_dish: Optional[str] = None
    matched_map_dish: Optional[str] = None
    file_id: Optional[str] = None
    match_confidence: MatchConfidence = "none"
    source: Literal["radish_label", "radish_cached", "photo_estimate"] = "photo_estimate"
    status: ItemStatus = "estimated_from_photo"
    macros: NutritionFacts


class MealPhotoAnalysis(BaseModel):
    """Response schema for POST /api/analyze-meal."""

    meal_title: str
    analyzed_at: str
    model: str
    menu_date: Optional[str] = None
    notes: Optional[str] = None
    items: list[PhotoDetectedItem] = Field(default_factory=list)
    totals: NutritionFacts = Field(default_factory=NutritionFacts)
