from __future__ import annotations

import re
import unittest

from travelbot.web_data import AIRLINE_CATALOG, AIRPORT_CATALOG

AIRPORT_CODE = re.compile(r"^[A-Z]{3}$")
AIRLINE_CODE = re.compile(r"^[A-Z0-9]{2}$")

EXPECTED_AIRPORTS_BY_COUNTRY = {
    "日本": [
        "NRT", "HND", "KIX", "NGO", "FUK", "CTS", "OKA", "KOJ",
        "KMJ", "SDJ", "HIJ", "OKJ", "HKD", "TAK", "KMQ", "ISG",
    ],
    "韓國": ["ICN", "GMP", "PUS", "CJU", "TAE", "CJJ", "YNY", "MWX"],
    "香港": ["HKG"],
    "澳門": ["MFM"],
    "中國": [
        "PEK", "PKX", "PVG", "SHA", "CAN", "SZX", "CTU", "TFU",
        "CKG", "XMN", "FOC", "HGH", "NKG", "WUH", "CSX", "TAO",
        "TSN", "DLC", "SHE", "HRB", "CGO", "XIY", "KMG", "HAK",
        "SYX", "URC", "LXA", "NNG", "KWL", "HET", "LHW", "INC",
        "XNN", "TNA", "HFE", "KHN", "NGB", "WNZ", "JJN", "SWA",
        "ZUH",
    ],
    "泰國": ["BKK", "DMK", "HKT", "CNX", "USM", "CEI", "KBV", "HDY"],
    "越南": ["SGN", "HAN", "DAD", "PQC", "CXR", "DLI", "HPH", "HUI"],
    "新加坡": ["SIN"],
    "義大利": [
        "FCO", "MXP", "BGY", "VCE", "NAP", "BLQ", "FLR", "PSA",
        "CTA", "PMO", "CAG", "TRN", "VRN", "GOA", "BRI", "SUF",
        "TRS",
    ],
    "德國": [
        "FRA", "MUC", "BER", "DUS", "HAM", "CGN", "STR", "NUE",
        "HAJ", "LEJ",
    ],
    "法國": [
        "CDG", "ORY", "NCE", "LYS", "MRS", "TLS", "BOD", "NTE",
        "LIL", "BSL", "SXB", "MPL",
    ],
    "奧地利": ["VIE", "SZG", "INN", "LNZ", "GRZ", "KLU"],
    "捷克": ["PRG", "BRQ", "OSR"],
    "英國": [
        "LHR", "LGW", "STN", "LTN", "LCY", "MAN", "BHX", "EDI",
        "GLA", "BRS", "LPL", "NCL", "BFS", "EMA", "LBA",
    ],
    "澳洲": ["SYD", "MEL", "BNE", "PER", "ADL", "OOL", "CNS", "DRW", "HBA", "CBR"],
    "美國": [
        "JFK", "EWR", "LAX", "SFO", "SEA", "LAS", "PHX", "DEN",
        "DFW", "IAH", "ORD", "ATL", "MIA", "MCO", "BOS", "IAD",
        "PHL", "DTW", "MSP", "HNL",
    ],
}


class AirportCatalogTests(unittest.TestCase):
    def test_AC2_catalog_has_unique_valid_codes_and_names(self) -> None:
        codes = [entry["code"] for entry in AIRPORT_CATALOG]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(len(codes), 177)
        for entry in AIRPORT_CATALOG:
            with self.subTest(entry=entry):
                self.assertRegex(entry["code"], AIRPORT_CODE)
                self.assertTrue(entry["zh"].strip())
                self.assertTrue(entry["en"].strip())
                self.assertIsInstance(entry["country"], str)
                self.assertTrue(entry["country"].strip())

    def test_AC2_catalog_matches_final_country_and_code_lists(self) -> None:
        by_country: dict[str, list[str]] = {}
        for entry in AIRPORT_CATALOG:
            by_country.setdefault(entry["country"], []).append(entry["code"])
        self.assertEqual(set(by_country), set(EXPECTED_AIRPORTS_BY_COUNTRY))
        self.assertEqual(by_country, EXPECTED_AIRPORTS_BY_COUNTRY)
        self.assertEqual(
            sum(len(codes) for codes in by_country.values()),
            177,
        )

    def test_AC2_catalog_excludes_removed_and_domestic_airports(self) -> None:
        codes = {entry["code"] for entry in AIRPORT_CATALOG}
        removed = {
            # Taiwan
            "TPE", "TSA", "KHH", "RMQ", "TNN", "TTT", "HUN", "KNH",
            "MZG", "LZN",
            # Other Asian countries removed from the catalog
            "KUL", "PEN", "BKI", "DPS", "CGK", "MNL", "CEB", "PNH",
            "REP", "RGN", "VTE", "LPQ", "BWN", "DIL",
            # Domestic-only or small airports in kept countries
            "ITM", "AOJ", "KIJ", "MMJ", "UKB", "TOY", "MYJ", "KCZ",
            "IBR", "FKS", "KWJ", "RSU", "USN", "KUV", "HIN", "WJU",
            "KPO", "UTH", "NST", "VDH", "VCA", "LIN", "TSF", "OLB",
            "TAR", "REG", "AHO", "PSR", "AOI", "PEG", "RMI", "EBA",
            "CIY", "LMP", "PNL",
        }
        self.assertEqual(codes & removed, set())

    def test_AC2_catalog_covers_new_and_retained_examples(self) -> None:
        by_code = {entry["code"]: entry for entry in AIRPORT_CATALOG}
        examples = {
            "FUK": ("福岡", "Fukuoka", "日本"),
            "KIX": ("關西", "Kansai", "日本"),
            "MWX": ("務安", "Muan", "韓國"),
            "HKG": ("香港", "Hong Kong", "香港"),
            "MFM": ("澳門", "Macau", "澳門"),
            "PEK": ("北京", "Beijing", "中國"),
            "BKK": ("曼谷", "Suvarnabhumi", "泰國"),
            "SGN": ("胡志明", "Tan Son Nhat", "越南"),
            "SIN": ("新加坡", "Changi", "新加坡"),
            "FCO": ("羅馬", "Fiumicino", "義大利"),
            "MXP": ("米蘭", "Malpensa", "義大利"),
            "FRA": ("法蘭克福", "Frankfurt", "德國"),
            "MUC": ("慕尼黑", "Munich", "德國"),
            "CDG": ("巴黎", "Charles de Gaulle", "法國"),
            "NCE": ("尼斯", "Nice", "法國"),
            "VIE": ("維也納", "Vienna", "奧地利"),
            "PRG": ("布拉格", "Prague", "捷克"),
            "LHR": ("倫敦", "Heathrow", "英國"),
            "MAN": ("曼徹斯特", "Manchester", "英國"),
            "SYD": ("雪梨", "Sydney", "澳洲"),
            "MEL": ("墨爾本", "Melbourne", "澳洲"),
            "JFK": ("紐約", "John F. Kennedy", "美國"),
            "LAX": ("洛杉磯", "Los Angeles", "美國"),
            "SFO": ("舊金山", "San Francisco", "美國"),
            "ORD": ("芝加哥", "O'Hare", "美國"),
        }
        for code, (zh_part, en_part, country) in examples.items():
            with self.subTest(code=code):
                entry = by_code[code]
                self.assertIn(zh_part, entry["zh"])
                self.assertIn(en_part, entry["en"])
                self.assertEqual(entry["country"], country)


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
