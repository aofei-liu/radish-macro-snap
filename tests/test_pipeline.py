"""Unit tests for the Radish menu, matching, image validation, cache, and macro pipeline."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from src.image_fetcher import detect_image_format, is_png_bytes, looks_like_auth_wall
from src.macro_parser import MacroParser, NutritionCache, parse_ocr_text_to_macros
from src.matcher import DishMatcher, normalize_dish_name
from src.menu_fetcher import ParsedMenu, ParsedMenuDish, parse_menu_html
from src.refresh_map import parse_nutrition_map_html
from src.schemas import NutritionFacts
from src.secret_check import scan_text
from src.service import refresh_today


SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class TestMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.sample_map = {
            "Plated Bbq Pulled Pork Sandwich": "id_bbq_pork_123456789012345",
            "Plated Chef Maria Mazon Tofu In Sesame Mole": "id_tofu_mole_12345678901234",
            "Plated Butterbean Tempeh Tikka Masala": "id_tikka_123456789012345678",
            "Jasmine Rice (1)": "id_jasmine_1_12345678901234",
            "Jasmine Rice": "id_jasmine_base_12345678901",
            "Thai Bbq Pork": "id_thai_pork_12345678901234",
            "Thai Bbq Tofu": "id_thai_tofu_12345678901234",
            "Plated Tuna Niçoise": "id_tuna_nicoise_12345678901",
        }
        self.matcher = DishMatcher(self.sample_map)

    def test_normalization_strips_prefixes_and_accents(self) -> None:
        self.assertEqual(
            normalize_dish_name("Plated Chef Maria Mazon Tofu In Sesame Mole"),
            "tofu in sesame mole",
        )
        self.assertEqual(normalize_dish_name("Plated Tuna Niçoise"), "tuna nicoise")
        self.assertEqual(normalize_dish_name("Jasmine Rice (2)"), "jasmine rice")
        self.assertEqual(
            normalize_dish_name("OMNIVORE: Chicken w/ Rice & Beans"),
            "chicken with rice and beans",
        )

    def test_exact_normalized_and_fuzzy_match(self) -> None:
        exact = self.matcher.match("Thai Bbq Pork")
        self.assertEqual(exact.confidence, "exact")
        self.assertEqual(exact.file_id, "id_thai_pork_12345678901234")

        norm = self.matcher.match("BBQ Pulled Pork Sandwich")
        self.assertEqual(norm.confidence, "normalized")
        self.assertEqual(norm.file_id, "id_bbq_pork_123456789012345")

        chef_stripped = self.matcher.match("Tofu in Sesame Mole")
        self.assertEqual(chef_stripped.confidence, "normalized")
        self.assertEqual(chef_stripped.file_id, "id_tofu_mole_12345678901234")

        base_preferred = self.matcher.match("Jasmine Rice")
        self.assertEqual(base_preferred.file_id, "id_jasmine_base_12345678901")

        fuzzy = self.matcher.match("Butterbean Tempeh Tikka")
        self.assertEqual(fuzzy.confidence, "fuzzy")
        self.assertEqual(fuzzy.file_id, "id_tikka_123456789012345678")

    def test_unmapped_and_ambiguous_fail_safely(self) -> None:
        miss = self.matcher.match("Cosmic Rainbow Unicorn Soup")
        self.assertEqual(miss.confidence, "none")
        self.assertIsNone(miss.file_id)

        amb = self.matcher.match("Thai Bbq")
        self.assertIn(amb.confidence, {"ambiguous", "none"})
        self.assertIsNone(amb.file_id)

    def test_real_catalog_loads_all_476_entries(self) -> None:
        map_path = Path(__file__).resolve().parent.parent / "data" / "radish_nutrition_map.json"
        real_matcher = DishMatcher.from_json(map_path)
        self.assertEqual(len(real_matcher.nutrition_map), 476)
        hit = real_matcher.match("BBQ Pulled Pork Sandwich")
        self.assertEqual(hit.file_id, "1hvew1-hfZ5SsYItIBUFENw10RFmeDhIh")

        # Real Dec 2026 Radish menu dishes:
        pork = real_matcher.match("Peruvian Grilled Pork Loin")
        self.assertIsNotNone(pork.file_id)
        self.assertIn("Peruvian Grilled Pork Loin", pork.matched_name or "")

        favetta = real_matcher.match("Favetta Mushroom & Eggplant Bolognese over Polenta Cakes")
        self.assertEqual(favetta.confidence, "normalized")

        falafel = real_matcher.match("Chef Brandon Rosen English Pea Falafel with Quinoa Salad")
        self.assertEqual(falafel.confidence, "normalized")


class TestImageValidation(unittest.TestCase):
    def test_png_magic_bytes_and_format(self) -> None:
        self.assertTrue(is_png_bytes(SAMPLE_PNG))
        self.assertEqual(detect_image_format(SAMPLE_PNG), "png")
        self.assertEqual(detect_image_format(b"\xff\xd8\xff\xe0" + b"\x00" * 10), "jpeg")
        self.assertFalse(is_png_bytes(b"<!DOCTYPE html><html>Sign in</html>"))
        self.assertIsNone(detect_image_format(b"not an image"))

    def test_auth_wall_detection(self) -> None:
        self.assertTrue(looks_like_auth_wall(b"<!doctype html><html>login</html>"))
        self.assertTrue(
            looks_like_auth_wall(
                SAMPLE_PNG,
                content_type="text/html; charset=utf-8",
            )
        )
        self.assertTrue(
            looks_like_auth_wall(
                SAMPLE_PNG,
                final_url="https://accounts.google.com/ServiceLogin",
            )
        )
        self.assertFalse(
            looks_like_auth_wall(
                SAMPLE_PNG,
                content_type="image/png",
                final_url="https://lh3.googleusercontent.com/d/abc=w1200",
            )
        )


class TestSchemaAndCache(unittest.TestCase):
    def test_nutrition_facts_schema_and_scaling(self) -> None:
        facts = NutritionFacts(
            serving_size="1 sandwich (250g)",
            calories=520,
            total_fat_g=18,
            total_carbs_g=54,
            protein_g=34,
            sodium_mg=890,
            allergens="Wheat, Soy",
        )
        self.assertEqual(facts.allergens, ["Wheat", "Soy"])
        half = facts.scale(0.5)
        self.assertEqual(half.calories, 260.0)
        self.assertEqual(half.protein_g, 17.0)

        with self.assertRaises(ValidationError):
            NutritionFacts(calories=-10)

    def test_ocr_regex_parser(self) -> None:
        ocr_text = (
            "Nutrition Facts Serving size 1 cup (240g) Calories 410 "
            "Total Fat 14g Saturated Fat 3g Trans Fat 0g Cholesterol 65mg "
            "Sodium 620mg Total Carbohydrate 42g Dietary Fiber 6g "
            "Total Sugars 8g Includes 3g Added Sugars Protein 28g "
            "Contains: Soy, Sesame."
        )
        macros = parse_ocr_text_to_macros(ocr_text)
        self.assertEqual(macros.calories, 410.0)
        self.assertEqual(macros.total_fat_g, 14.0)
        self.assertEqual(macros.total_carbs_g, 42.0)
        self.assertEqual(macros.protein_g, 28.0)
        self.assertEqual(macros.fiber_g, 6.0)
        self.assertEqual(macros.added_sugars_g, 3.0)
        self.assertIn("Soy", macros.allergens)

    def test_live_default_and_opt_in_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = NutritionCache(Path(tmp) / "cache.json")
            calls = {"n": 0}

            def fake_vision(_bytes: bytes, _mime: str) -> NutritionFacts:
                calls["n"] += 1
                return NutritionFacts(calories=350, protein_g=25, total_carbs_g=30, total_fat_g=12)

            parser = MacroParser(cache=cache, vision_fn=fake_vision, allow_ocr_fallback=False)
            # Default live-first mode always re-parses fresh
            m1, _src1, hit1 = parser.parse("file_abc", SAMPLE_PNG, dish_name="Test Dish")
            m2, _src2, hit2 = parser.parse("file_abc", SAMPLE_PNG, dish_name="Test Dish")
            self.assertFalse(hit1)
            self.assertFalse(hit2)
            self.assertEqual(calls["n"], 2)

            # Opt-in cache skips redundant vision calls
            m3, _src3, hit3 = parser.parse("file_opt", SAMPLE_PNG, dish_name="Opt Dish", use_cache=True)
            m4, _src4, hit4 = parser.parse("file_opt", SAMPLE_PNG, dish_name="Opt Dish", use_cache=True)
            self.assertFalse(hit3)
            self.assertTrue(hit4)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(m1.calories, m2.calories)
            self.assertEqual(m3.calories, m4.calories)


class TestMenuParserAndRefresh(unittest.TestCase):
    def test_menu_html_parsing(self) -> None:
        html = """
        <html><body><main>
          <h1>CZI Lunch Menu</h1>
          <p>Monday, December 28, 2026</p>
          <p>11:30 AM - 1:30 PM</p>
          <h2>OMNIVORE</h2>
          <p>Cuban Mojo Chicken (GF, DF) - citrus marinated grilled chicken thigh</p>
          <h2>HERBIVORE</h2>
          <li>Tofu in Sesame Mole (V)</li>
          <h3>FAST FARE</h3>
          <p>BBQ Pulled Pork Sandwich</p>
        </main></body></html>
        """
        parsed = parse_menu_html(html)
        self.assertIn("December 28, 2026", parsed.date)
        self.assertEqual(len(parsed.items), 3)
        self.assertEqual(parsed.items[0].station, "OMNIVORE")
        self.assertEqual(parsed.items[0].dish_name, "Cuban Mojo Chicken")
        self.assertEqual(parsed.items[0].dietary_tags, ["GF", "DF"])
        self.assertEqual(parsed.items[2].station, "FAST FARE")

    def test_menu_html_filters_radish_loader_and_team_boilerplate(self) -> None:
        html = """
        <html><body><main>
          <p>We would love to hear about your experience!</p>
          <p>Share Feedback</p>
          <p>Lunch: 11:30am–1:30pm</p>
          <p>Loading menu data...</p>
          <p>Have questions? Reach out to our team!</p>
          <p>Learn more about Our Approach →</p>
          <p>Meet the Team</p>
          <p>Account Manager</p>
          <p>molly@myradish.com</p>
          <p>Chef de Cuisine</p>
          <p>Sous Chef</p>
          <p>food for the future of work</p>
        </main></body></html>
        """
        parsed = parse_menu_html(html)
        self.assertEqual(parsed.items, [])

    def test_refresh_today_uses_cache_and_marks_unmapped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            map_path = tmp_path / "map.json"
            map_path.write_text(
                json.dumps({"Plated Bbq Pulled Pork Sandwich": "1hvew1-hfZ5SsYltIBUFENw10RFmeDhIh"}),
                encoding="utf-8",
            )
            cache_path = tmp_path / "cache.json"
            cache = NutritionCache(cache_path)
            cache.set(
                "1hvew1-hfZ5SsYltIBUFENw10RFmeDhIh",
                NutritionFacts(calories=590, protein_g=32, total_carbs_g=48, total_fat_g=29),
                dish_name="BBQ Pulled Pork Sandwich",
                source="seed",
            )
            menu = ParsedMenu(
                date="2026-12-28",
                lunch_window="11:30 AM - 1:30 PM",
                source_url="https://www.myradish.com/czi-menu",
                items=[
                    ParsedMenuDish(
                        slot="FAST FARE",
                        station="FAST FARE",
                        dish_name="BBQ Pulled Pork Sandwich",
                        raw_label="BBQ Pulled Pork Sandwich",
                    ),
                    ParsedMenuDish(
                        slot="OMNIVORE",
                        station="OMNIVORE",
                        dish_name="Mystery Seasonal Dish",
                        raw_label="Mystery Seasonal Dish",
                    ),
                ],
            )
            out_path = tmp_path / "today.json"
            result = refresh_today(
                map_path=map_path,
                output_path=out_path,
                cache_path=cache_path,
                image_cache_dir=tmp_path / "images",
                menu_override=menu,
                use_cache=True,
                allow_ocr_fallback=False,
            )
            self.assertTrue(out_path.exists())
            self.assertEqual(result.status, "partial")
            self.assertEqual(result.data_source, "cache")
            self.assertEqual(result.summary["cached"], 1)
            self.assertEqual(result.summary["unmapped_dish"], 1)
            self.assertEqual(result.items[0].macros.calories, 590.0)

    def test_live_nutrition_map_html_parser(self) -> None:
        html = """
        <html><body>
          <li>Cuban Mojo Chicken <a href="https://drive.google.com/thumbnail?sz=w1200&id=1nfAqzS-BLedH6bjWCHpHrGzpn6CsvTP2">[View]</a></li>
          <li>Black Beans <a href="https://drive.google.com/file/d/1FOWrXEDkInSZHcL-jqGin8DTQo8pqYAF/view">View</a></li>
        </body></html>
        """
        parsed = parse_nutrition_map_html(html)
        self.assertEqual(parsed["Cuban Mojo Chicken"], "1nfAqzS-BLedH6bjWCHpHrGzpn6CsvTP2")
        self.assertEqual(parsed["Black Beans"], "1FOWrXEDkInSZHcL-jqGin8DTQo8pqYAF")


class TestSecretCheck(unittest.TestCase):
    def test_detects_leaked_keys_without_false_positives(self) -> None:
        fake_gemini = "AIza" + "A" * 35
        fake_gh = "ghp_" + "b" * 36
        self.assertTrue(scan_text(f"const k = '{fake_gemini}';", "sample.js"))
        self.assertTrue(scan_text(f"token = '{fake_gh}'", "sample.py"))
        self.assertEqual(scan_text('GEMINI_API_KEY: "YOUR_KEY"', "README.md"), [])
        self.assertEqual(scan_text('placeholder="AIza…"', "index.html"), [])


if __name__ == "__main__":
    unittest.main()
