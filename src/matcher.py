"""Dish name normalization and exact -> normalized -> fuzzy matching."""

from __future__ import annotations

import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Mapping, Optional

from .schemas import MatchResult


# Known chef / partner prefixes observed in radish_nutrition_map.json
PARTNER_PREFIXES = (
    "plated ",
    "basqueria ",
    "butterbean ",
    "burma love ",
    "omnivore ",
    "herbivore ",
    "fast fare ",
    "vegan ",
)

# Regex stripping leading "Chef First Last" (2-3 name tokens before dish)
_CHEF_PREFIX_RE = re.compile(
    r"^(?:plated\s+)?chef\s+(?:[a-z]+\s+){1,3}(?=[a-z])",
    re.IGNORECASE,
)
_KNOWN_CHEFS_RE = re.compile(
    r"^(?:chef\s+)?(?:brandon rosen|erik anderson|jason fox|kim alter|"
    r"maria mazon|nelson german|ravi kapur|tu david phu)\s+",
    re.IGNORECASE,
)
_PAREN_DUP_RE = re.compile(r"\s*\(\d+\)\s*$")
_STATION_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9 /&\-]{2,24}:\s*")


def strip_accents(text: str) -> str:
    """Fold accented characters (e.g. Niçoise -> Nicoise, Sautéed -> Sauteed)."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def normalize_dish_name(name: str, *, strip_prefixes: bool = True) -> str:
    """Normalize a dish name for deterministic matching."""
    text = strip_accents(name or "").strip()
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = _STATION_PREFIX_RE.sub("", text)
    text = _PAREN_DUP_RE.sub("", text)

    text = text.lower()
    text = re.sub(r"\bw/\s*", "with ", text)
    text = text.replace("&", " and ")
    text = text.replace("'", "")
    text = re.sub(r"[^a-z0-9\s]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    if strip_prefixes:
        changed = True
        while changed:
            changed = False
            for prefix in ("plated ", "omnivore ", "herbivore ", "fast fare "):
                if text.startswith(prefix):
                    text = text[len(prefix) :].strip()
                    changed = True
            new_text = _KNOWN_CHEFS_RE.sub("", text).strip()
            if new_text != text:
                text = new_text
                changed = True
            for partner in ("basqueria ", "butterbean ", "burma love "):
                if text.startswith(partner):
                    text = text[len(partner) :].strip()
                    changed = True

    return text


def _token_set_score(a: str, b: str) -> float:
    """Blend SequenceMatcher ratio with token Jaccard similarity."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    inter = len(ta & tb)
    union = len(ta | tb) or 1
    jaccard = inter / union
    containment = inter / max(1, min(len(ta), len(tb)))
    # Favor high containment when the shorter dish name is substantial (e.g.
    # menu title "Peruvian Grilled Pork Loin" matching full plated map name
    # "Peruvian Grilled Pork Loin With Steamed Rice And Grilled Broccolini").
    bonus = 0.0
    if min(len(ta), len(tb)) >= 2 and containment == 1.0:
        bonus = 0.08
    if min(len(ta), len(tb)) >= 3 and (a.startswith(b + " ") or b.startswith(a + " ")):
        bonus = max(bonus, 0.24)
    return min(1.0, 0.55 * seq + 0.45 * jaccard + bonus)


class DishMatcher:
    """Resolves menu dish labels against a dish_name -> Drive file_id map."""

    def __init__(
        self,
        nutrition_map: Mapping[str, str],
        *,
        fuzzy_threshold: float = 0.72,
        ambiguity_gap: float = 0.04,
    ) -> None:
        self.nutrition_map: dict[str, str] = {
            k.strip(): v.strip()
            for k, v in nutrition_map.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }
        self.fuzzy_threshold = fuzzy_threshold
        self.ambiguity_gap = ambiguity_gap

        self._exact_lower: dict[str, str] = {}
        self._by_norm: dict[str, list[str]] = {}
        for name in self.nutrition_map:
            self._exact_lower.setdefault(name.lower(), name)
            norm = normalize_dish_name(name, strip_prefixes=True)
            self._by_norm.setdefault(norm, []).append(name)

    @classmethod
    def from_json(
        cls,
        path: str | Path,
        *,
        fuzzy_threshold: float = 0.72,
        ambiguity_gap: float = 0.04,
    ) -> "DishMatcher":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            data,
            fuzzy_threshold=fuzzy_threshold,
            ambiguity_gap=ambiguity_gap,
        )

    def match(self, query: str) -> MatchResult:
        clean_query = (query or "").strip()
        if not clean_query:
            return MatchResult(query=query, confidence="none", score=0.0)

        # 1. Exact (case-insensitive) match
        exact_name = self._exact_lower.get(clean_query.lower())
        if exact_name:
            return MatchResult(
                query=clean_query,
                matched_name=exact_name,
                file_id=self.nutrition_map[exact_name],
                confidence="exact",
                score=1.0,
            )

        # 2. Normalized exact match (strips Plated/Chef/Partner/(1) suffixes)
        norm_q = normalize_dish_name(clean_query, strip_prefixes=True)
        norm_hits = self._by_norm.get(norm_q, [])
        if len(norm_hits) == 1:
            hit = norm_hits[0]
            return MatchResult(
                query=clean_query,
                matched_name=hit,
                file_id=self.nutrition_map[hit],
                confidence="normalized",
                score=0.98,
            )
        if len(norm_hits) > 1:
            # Prefer a non-numbered base entry if present; else prefer the one
            # with highest raw similarity to the query.
            ranked = sorted(
                norm_hits,
                key=lambda n: (
                    not bool(_PAREN_DUP_RE.search(n)),
                    SequenceMatcher(None, clean_query.lower(), n.lower()).ratio(),
                ),
                reverse=True,
            )
            best = ranked[0]
            return MatchResult(
                query=clean_query,
                matched_name=best,
                file_id=self.nutrition_map[best],
                confidence="normalized",
                score=0.96,
                candidates=[
                    {"name": n, "file_id": self.nutrition_map[n], "score": 0.96}
                    for n in ranked[:5]
                ],
            )

        # 3. Fuzzy match across normalized keys
        scored: list[tuple[float, str]] = []
        raw_q_no_prefix = normalize_dish_name(clean_query, strip_prefixes=False)
        for name in self.nutrition_map:
            norm_cand = normalize_dish_name(name, strip_prefixes=True)
            s = _token_set_score(norm_q, norm_cand)
            # Small bonus when raw plated/chef form also aligns
            s_raw = _token_set_score(raw_q_no_prefix, normalize_dish_name(name, strip_prefixes=False))
            score = round(max(s, s_raw), 4)
            if score >= 0.45:
                scored.append((score, name))

        scored.sort(key=lambda item: item[0], reverse=True)
        top_candidates = [
            {"name": n, "file_id": self.nutrition_map[n], "score": s}
            for s, n in scored[:5]
        ]

        if not scored or scored[0][0] < self.fuzzy_threshold:
            return MatchResult(
                query=clean_query,
                confidence="none",
                score=scored[0][0] if scored else 0.0,
                candidates=top_candidates,
            )

        best_score, best_name = scored[0]
        # Fail loudly on genuinely ambiguous matches (different base dishes tied closely)
        best_base = normalize_dish_name(best_name, strip_prefixes=True)
        competing = [
            (s, n)
            for s, n in scored[1:]
            if normalize_dish_name(n, strip_prefixes=True) != best_base
            and (best_score - s) < self.ambiguity_gap
        ]
        if competing:
            return MatchResult(
                query=clean_query,
                confidence="ambiguous",
                score=best_score,
                candidates=top_candidates,
            )

        return MatchResult(
            query=clean_query,
            matched_name=best_name,
            file_id=self.nutrition_map[best_name],
            confidence="fuzzy",
            score=best_score,
            candidates=top_candidates,
        )

    def search(self, query: str, limit: int = 12) -> list[dict[str, object]]:
        """Return top matching dishes for UI autocomplete/search."""
        q = (query or "").strip()
        if not q:
            return [
                {"name": name, "file_id": self.nutrition_map[name], "score": 1.0}
                for name in list(self.nutrition_map.keys())[:limit]
            ]
        norm_q = normalize_dish_name(q, strip_prefixes=True)
        results: list[tuple[float, str]] = []
        for name in self.nutrition_map:
            norm_n = normalize_dish_name(name, strip_prefixes=True)
            if norm_q in norm_n:
                score = 0.9 + 0.1 * (len(norm_q) / max(1, len(norm_n)))
            else:
                score = _token_set_score(norm_q, norm_n)
            if score >= 0.42:
                results.append((round(score, 3), name))
        results.sort(key=lambda item: (-item[0], item[1]))
        return [
            {"name": n, "file_id": self.nutrition_map[n], "score": s}
            for s, n in results[:limit]
        ]


def load_nutrition_map(path: str | Path) -> dict[str, str]:
    """Load and validate a dish_name -> file_id JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return {str(k).strip(): str(v).strip() for k, v in data.items()}
