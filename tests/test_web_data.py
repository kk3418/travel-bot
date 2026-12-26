from __future__ import annotations

import unittest

from travelbot.codes import AIRLINE_PATTERN, AIRPORT_PATTERN
from travelbot.web_data import AIRLINE_CATALOG, AIRPORT_CATALOG

EXPECTED_AIRPORTS_BY_COUNTRY = {
    "日本": [
        "NRT", "HND", "KIX", "NGO", "FUK", "CTS", "OKA", "KOJ",
        "KMJ", "SDJ", "HIJ", "OKJ", "HKD", "TAK", "KMQ", "ISG",
    ],
    "韓國": ["ICN", "GMP", "PUS", "CJU", "TAE", "CJJ"],
    "香港": ["HKG"],
    "澳門": ["MFM"],
    "中國": [
        "PEK", "PVG", "SHA", "CAN", "SZX", "CTU", "TFU", "CKG",
        "XMN", "FOC", "HGH", "NKG", "WUH", "TAO", "CGO", "NGB",
    ],
    "泰國": ["BKK", "DMK", "HKT", "CNX"],
    "越南": ["SGN", "HAN", "DAD", "PQC"],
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
        self.assertEqual(len(codes), 142)
        for entry in AIRPORT_CATALOG:
            with self.subTest(entry=entry):
                self.assertRegex(entry["code"], AIRPORT_PATTERN)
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
            142,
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
            # Asian airports without scheduled passenger flights to Taiwan
            "YNY", "MWX",
            "PKX", "CSX", "TSN", "DLC", "SHE", "HRB", "XIY", "KMG",
            "HAK", "SYX", "URC", "LXA", "NNG", "KWL", "HET", "LHW",
            "INC", "XNN", "TNA", "HFE", "KHN", "WNZ", "JJN", "SWA",
            "ZUH",
            "USM", "CEI", "KBV", "HDY",
            "CXR", "DLI", "HPH", "HUI",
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
            "CJJ": ("清州", "Cheongju", "韓國"),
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


EXPECTED_AIRLINES = {
    '3U': ('四川航空', 'Sichuan Airlines'),
    '5J': ('宿霧太平洋航空', 'Cebu Pacific'),
    '6E': ('靛藍航空', 'IndiGo'),
    '6J': ('空之子航空', 'Solaseed Air'),
    '7C': ('濟州航空', 'Jeju Air'),
    '7G': ('星悅航空', 'StarFlyer'),
    '9C': ('春秋航空', 'Spring Airlines'),
    'AA': ('美國航空', 'American Airlines'),
    'AC': ('加拿大航空', 'Air Canada'),
    'AE': ('華信航空', 'Mandarin Airlines'),
    'AF': ('法國航空', 'Air France'),
    'AI': ('印度航空', 'Air India'),
    'AK': ('亞洲航空', 'AirAsia'),
    'AM': ('墨西哥航空', 'Aeroméxico'),
    'AS': ('阿拉斯加航空', 'Alaska Airlines'),
    'AY': ('芬蘭航空', 'Finnair'),
    'AZ': (None, 'ITA Airways'),
    'B6': ('捷藍航空', 'JetBlue'),
    'B7': ('立榮航空', 'UNI Air'),
    'BA': ('英國航空', 'British Airways'),
    'BC': ('天馬航空', 'Skymark Airlines'),
    'BG': ('孟加拉航空', 'Biman Bangladesh Airlines'),
    'BI': ('汶萊皇家航空', 'Royal Brunei Airlines'),
    'BR': ('長榮航空', 'EVA Air'),
    'BX': ('釜山航空', 'Air Busan'),
    'BY': ('途易航空', 'TUI Airways'),
    'CA': ('中國國際航空', 'Air China'),
    'CI': ('中華航空', 'China Airlines'),
    'CM': ('巴拿馬航空', 'Copa Airlines'),
    'CX': ('國泰航空', 'Cathay Pacific'),
    'CZ': ('中國南方航空', 'China Southern Airlines'),
    'D7': ('全亞洲航空', 'AirAsia X'),
    'DD': ('皇雀航空', 'Nok Air'),
    'DE': ('神鷹航空', 'Condor'),
    'DL': ('達美航空', 'Delta Air Lines'),
    'DY': ('挪威航空', 'Norwegian Air Shuttle'),
    'EI': ('愛爾蘭航空', 'Aer Lingus'),
    'EK': ('阿聯酋航空', 'Emirates'),
    'EW': ('歐洲之翼航空', 'Eurowings'),
    'EY': ('阿提哈德航空', 'Etihad Airways'),
    'F9': ('邊疆航空', 'Frontier Airlines'),
    'FD': ('泰國亞洲航空', 'Thai AirAsia'),
    'FI': ('冰島航空', 'Icelandair'),
    'FM': ('上海航空', 'Shanghai Airlines'),
    'FR': (None, 'Ryanair'),
    'FZ': ('杜拜航空', 'flydubai'),
    'G9': ('阿拉伯航空', 'Air Arabia'),
    'GA': ('印尼鷹航空', 'Garuda Indonesia'),
    'GF': ('海灣航空', 'Gulf Air'),
    'GK': ('捷星日本', 'Jetstar Japan'),
    'GS': ('天津航空', 'Tianjin Airlines'),
    'HB': ('大灣區航空', 'Greater Bay Airlines'),
    'HO': ('吉祥航空', 'Juneyao Air'),
    'HU': ('海南航空', 'Hainan Airlines'),
    'HX': ('香港航空', 'Hong Kong Airlines'),
    'HY': ('烏茲別克航空', 'Uzbekistan Airways'),
    'IB': ('伊比利亞航空', 'Iberia'),
    'ID': ('印尼峇迪航空', 'Batik Air'),
    'IT': ('台灣虎航', 'Tigerair Taiwan'),
    'IX': ('印度快運航空', 'Air India Express'),
    'J2': ('亞塞拜然航空', 'Azerbaijan Airlines'),
    'JL': ('日本航空', 'Japan Airlines'),
    'JT': ('獅子航空', 'Lion Air'),
    'JX': ('星宇航空', 'STARLUX Airlines'),
    'K6': ('柬埔寨吳哥航空', 'Cambodia Angkor Air'),
    'KB': ('不丹航空', 'Drukair'),
    'KC': ('阿斯塔納航空', 'Air Astana'),
    'KE': ('大韓航空', 'Korean Air'),
    'KL': ('荷蘭皇家航空', 'KLM'),
    'KY': ('昆明航空', 'Kunming Airlines'),
    'LH': ('德國漢莎航空', 'Lufthansa'),
    'LJ': ('真航空', 'Jin Air'),
    'LO': ('波蘭航空', 'LOT Polish Airlines'),
    'LS': (None, 'Jet2.com'),
    'LX': ('瑞士國際航空', 'Swiss International Air Lines'),
    'LY': ('以色列航空', 'El Al'),
    'ME': ('中東航空', 'Middle East Airlines'),
    'MF': ('廈門航空', 'XiamenAir'),
    'MH': ('馬來西亞航空', 'Malaysia Airlines'),
    'MM': ('樂桃航空', 'Peach Aviation'),
    'MU': ('中國東方航空', 'China Eastern Airlines'),
    'NH': ('全日空', 'All Nippon Airways'),
    'NU': ('日本越洋航空', 'Japan Transocean Air'),
    'NX': ('澳門航空', 'Air Macau'),
    'OD': ('馬來西亞峇迪航空', 'Batik Air Malaysia'),
    'OM': ('蒙古航空', 'MIAT Mongolian Airlines'),
    'OS': ('奧地利航空', 'Austrian Airlines'),
    'OZ': ('韓亞航空', 'Asiana Airlines'),
    'PC': ('飛馬航空', 'Pegasus Airlines'),
    'PG': ('曼谷航空', 'Bangkok Airways'),
    'PK': ('巴基斯坦國際航空', 'Pakistan International Airlines'),
    'PR': ('菲律賓航空', 'Philippine Airlines'),
    'QH': ('越竹航空', 'Bamboo Airways'),
    'QP': ('阿卡薩航空', 'Akasa Air'),
    'QR': ('卡達航空', 'Qatar Airways'),
    'QV': ('寮國航空', 'Lao Airlines'),
    'QZ': ('印尼亞洲航空', 'Indonesia AirAsia'),
    'RJ': ('皇家約旦航空', 'Royal Jordanian'),
    'SC': ('山東航空', 'Shandong Airlines'),
    'SK': ('北歐航空', 'Scandinavian Airlines'),
    'SL': ('泰國獅子航空', 'Thai Lion Air'),
    'SN': ('布魯塞爾航空', 'Brussels Airlines'),
    'SQ': ('新加坡航空', 'Singapore Airlines'),
    'SU': ('俄羅斯航空', 'Aeroflot'),
    'SV': ('沙烏地阿拉伯航空', 'Saudia'),
    'TG': ('泰國航空', 'Thai Airways'),
    'TK': ('土耳其航空', 'Turkish Airlines'),
    'TP': ('葡萄牙航空', 'TAP Air Portugal'),
    'TR': ('酷航', 'Scoot'),
    'TS': ('加拿大越洋航空', 'Air Transat'),
    'TW': ('德威航空', "T'way Air"),
    'U2': (None, 'easyJet'),
    'UA': ('聯合航空', 'United Airlines'),
    'UB': ('緬甸國家航空', 'Myanmar National Airlines'),
    'UL': ('斯里蘭卡航空', 'SriLankan Airlines'),
    'UO': ('香港快運', 'HK Express'),
    'VJ': ('越捷航空', 'VietJet Air'),
    'VN': ('越南航空', 'Vietnam Airlines'),
    'VY': ('伏林航空', 'Vueling'),
    'VZ': ('泰國越捷航空', 'Thai VietJet Air'),
    'W6': (None, 'Wizz Air'),
    'WN': ('西南航空', 'Southwest Airlines'),
    'WS': ('西捷航空', 'WestJet'),
    'WY': ('阿曼航空', 'Oman Air'),
    'XJ': ('泰國亞洲航空長途', 'Thai AirAsia X'),
    'XY': ('納斯航空', 'flynas'),
    'Z2': ('菲律賓亞洲航空', 'Philippines AirAsia'),
    'ZE': ('易斯達航空', 'Eastar Jet'),
    'ZH': ('深圳航空', 'Shenzhen Airlines'),
}


class AirlineCatalogTests(unittest.TestCase):
    def test_AC2_catalog_matches_final_129_airlines(self) -> None:
        codes = [entry["code"] for entry in AIRLINE_CATALOG]
        self.assertEqual(len(codes), 129)
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(codes, sorted(EXPECTED_AIRLINES))
        by_code = {entry["code"]: entry for entry in AIRLINE_CATALOG}
        self.assertEqual(set(by_code), set(EXPECTED_AIRLINES))
        for code, (zh, en) in EXPECTED_AIRLINES.items():
            with self.subTest(code=code):
                entry = by_code[code]
                self.assertRegex(entry["code"], AIRLINE_PATTERN)
                self.assertEqual(entry["zh"], zh)
                self.assertEqual(entry["en"], en)
                self.assertTrue(entry["en"].strip())
                if entry["zh"] is not None:
                    self.assertTrue(entry["zh"].strip())

    def test_AC2_catalog_only_has_expected_english_fallbacks(self) -> None:
        null_zh_codes = {
            entry["code"]
            for entry in AIRLINE_CATALOG
            if entry["zh"] is None
        }
        self.assertEqual(null_zh_codes, {"AZ", "FR", "U2", "W6", "LS"})
        by_code = {entry["code"]: entry for entry in AIRLINE_CATALOG}
        self.assertEqual(by_code["LS"]["en"], "Jet2.com")

    def test_AC2_catalog_excludes_removed_regions(self) -> None:
        codes = {entry["code"] for entry in AIRLINE_CATALOG}
        removed = {
            # South America
            "LA", "AV", "AR", "G3", "AD",
            # Oceania
            "QF", "VA", "JQ", "NZ",
            # Africa
            "MS", "ET", "KQ", "SA", "AT", "AH", "WB",
        }
        self.assertEqual(codes & removed, set())

    def test_AC2_catalog_has_global_major_airline_names(self) -> None:
        by_code = {entry["code"]: entry for entry in AIRLINE_CATALOG}
        for code, zh, en in (
            ("AA", "美國航空", "American Airlines"),
            ("DL", "達美航空", "Delta Air Lines"),
            ("UA", "聯合航空", "United Airlines"),
            ("LX", "瑞士國際航空", "Swiss International Air Lines"),
            ("DE", "神鷹航空", "Condor"),
            ("EY", "阿提哈德航空", "Etihad Airways"),
            ("AI", "印度航空", "Air India"),
            ("6E", "靛藍航空", "IndiGo"),
            ("9C", "春秋航空", "Spring Airlines"),
            ("SU", "俄羅斯航空", "Aeroflot"),
        ):
            with self.subTest(code=code):
                self.assertEqual(by_code[code]["zh"], zh)
                self.assertEqual(by_code[code]["en"], en)


if __name__ == "__main__":
    unittest.main()
