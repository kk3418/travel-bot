from __future__ import annotations

import re
import unittest

from travelbot.web_data import AIRLINE_CATALOG, AIRPORT_CATALOG

AIRPORT_CODE = re.compile(r"^[A-Z]{3}$")
AIRLINE_CODE = re.compile(r"^[A-Z0-9]{2}$")


class AirportCatalogTests(unittest.TestCase):
    def test_catalog_has_unique_valid_codes_and_names(self) -> None:
        codes = [entry["code"] for entry in AIRPORT_CATALOG]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertGreaterEqual(len(codes), 100)
        for entry in AIRPORT_CATALOG:
            with self.subTest(entry=entry):
                self.assertRegex(entry["code"], AIRPORT_CODE)
                self.assertTrue(entry["zh"].strip())
                self.assertTrue(entry["en"].strip())
                self.assertIsInstance(entry["country"], str)
                self.assertTrue(entry["country"].strip())

    def test_catalog_country_labels_cover_all_regions(self) -> None:
        countries = {entry["country"] for entry in AIRPORT_CATALOG}
        self.assertEqual(
            countries,
            {
                "台灣",
                "日本",
                "韓國",
                "香港",
                "澳門",
                "中國",
                "泰國",
                "越南",
                "馬來西亞",
                "新加坡",
                "印尼",
                "菲律賓",
                "柬埔寨",
                "緬甸",
                "寮國",
                "汶萊",
                "東帝汶",
                "義大利",
            },
        )
        by_code = {entry["code"]: entry["country"] for entry in AIRPORT_CATALOG}
        for code, country in (
            ("TPE", "台灣"),
            ("FUK", "日本"),
            ("ICN", "韓國"),
            ("HKG", "香港"),
            ("MFM", "澳門"),
            ("PEK", "中國"),
            ("BKK", "泰國"),
            ("SGN", "越南"),
            ("KUL", "馬來西亞"),
            ("SIN", "新加坡"),
            ("DPS", "印尼"),
            ("MNL", "菲律賓"),
            ("PNH", "柬埔寨"),
            ("RGN", "緬甸"),
            ("VTE", "寮國"),
            ("BWN", "汶萊"),
            ("DIL", "東帝汶"),
            ("FCO", "義大利"),
        ):
            with self.subTest(code=code):
                self.assertEqual(by_code[code], country)

    def test_catalog_covers_requirement_regions_and_examples(self) -> None:
        by_code = {entry["code"]: entry for entry in AIRPORT_CATALOG}
        examples = {
            "TPE": ("桃園", "Taoyuan"),
            "NRT": ("成田", "Narita"),
            "FUK": ("福岡", "Fukuoka"),
            "KIX": ("關西", "Kansai"),
            "ICN": ("仁川", "Incheon"),
            "HKG": ("香港", "Hong Kong"),
            "MFM": ("澳門", "Macau"),
            "PEK": ("北京", "Beijing"),
            "PVG": ("上海", "Shanghai"),
            "BKK": ("曼谷", "Suvarnabhumi"),
            "SGN": ("胡志明", "Tan Son Nhat"),
            "HAN": ("河內", "Noi Bai"),
            "SIN": ("新加坡", "Changi"),
            "KUL": ("吉隆坡", "Kuala Lumpur"),
            "DPS": ("峇里島", "Ngurah Rai"),
            "MNL": ("馬尼拉", "Ninoy Aquino"),
            "PNH": ("金邊", "Phnom Penh"),
            "REP": ("暹粒", "Siem Reap"),
            "RGN": ("仰光", "Yangon"),
            "VTE": ("永珍", "Wattay"),
            "FCO": ("羅馬", "Fiumicino"),
            "MXP": ("米蘭", "Malpensa"),
            "VCE": ("威尼斯", "Venice"),
            "NAP": ("那不勒斯", "Naples"),
        }
        for code, (zh_part, en_part) in examples.items():
            with self.subTest(code=code):
                entry = by_code[code]
                self.assertIn(zh_part, entry["zh"])
                self.assertIn(en_part, entry["en"])


class AirlineCatalogTests(unittest.TestCase):
    def test_catalog_has_unique_valid_codes(self) -> None:
        codes = [entry["code"] for entry in AIRLINE_CATALOG]
        self.assertEqual(len(codes), len(set(codes)))
        for entry in AIRLINE_CATALOG:
            with self.subTest(entry=entry):
                self.assertRegex(entry["code"], AIRLINE_CODE)
                en = entry["en"]
                self.assertTrue(isinstance(en, str) and en.strip())
                self.assertTrue(
                    entry["zh"] is None
                    or isinstance(entry["zh"], str)
                )

    def test_catalog_has_chinese_names_and_english_fallbacks(self) -> None:
        by_code = {entry["code"]: entry for entry in AIRLINE_CATALOG}
        for code, zh in (
            ("CI", "中華航空"),
            ("BR", "長榮航空"),
            ("JL", "日本航空"),
            ("CX", "國泰航空"),
            ("JX", "星宇航空"),
            ("IT", "台灣虎航"),
        ):
            with self.subTest(code=code):
                self.assertEqual(by_code[code]["zh"], zh)
        for code, en in (
            ("U2", "easyJet"),
            ("FR", "Ryanair"),
            ("AZ", "ITA Airways"),
        ):
            with self.subTest(code=code):
                self.assertIsNone(by_code[code]["zh"])
                self.assertEqual(by_code[code]["en"], en)


if __name__ == "__main__":
    unittest.main()
