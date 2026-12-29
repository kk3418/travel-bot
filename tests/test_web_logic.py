from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGIC_JS = ROOT / "travelbot" / "web" / "logic.js"

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


class _ElementAncestors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, dict[str, str]]] = []
        self.ancestors: dict[str, list[str]] = {}

    def _record(self, attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        attr_map = {name: value or "" for name, value in attrs}
        element_id = attr_map.get("id", "")
        if element_id:
            self.ancestors[element_id] = [
                ancestor_attrs.get("id", "")
                for _, ancestor_attrs in self._stack
                if ancestor_attrs.get("id")
            ]
        return attr_map

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        attr_map = self._record(attrs)
        if tag not in _VOID_TAGS:
            self._stack.append((tag, attr_map))

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self._record(attrs)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break


class WebLogicNodeTests(unittest.TestCase):
    """AC-2/3/4/5/7 front-end pure logic checked with Node."""

    def test_logic_js_functions(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required for JS logic tests")
        script = r"""
const assert = require("assert");
const L = require(process.argv[1]);

assert.strictEqual(L.parseIsoDate("2026-12-23"), Date.UTC(2026, 11, 23));
assert.strictEqual(L.parseIsoDate("2026-02-30"), null);
assert.strictEqual(L.parseIsoDate("2026-2-3"), null);

assert.strictEqual(L.adjustReturnDate("2027-02-08", "2027-02-01"), "2027-02-08");
assert.strictEqual(L.adjustReturnDate("2027-02-08", "2027-02-08"), "2027-02-08");
assert.strictEqual(L.adjustReturnDate("2027-02-08", "2027-02-15"), "2027-02-15");
assert.strictEqual(L.adjustReturnDate("2027-02-08", "2027-04-01"), "2027-04-01");
assert.strictEqual(L.adjustReturnDate("2027-02-08", ""), "");
assert.strictEqual(L.adjustReturnDate("", "2027-02-15"), "2027-02-15");

const airports = [
  { code: "FUK", zh: "福岡機場", en: "Fukuoka Airport", country: "日本" },
  { code: "KIX", zh: "關西國際機場", en: "Kansai International Airport", country: "日本" },
  { code: "FCO", zh: "羅馬菲烏米奇諾機場", en: "Leonardo da Vinci-Fiumicino Airport", country: "義大利" },
];
assert.deepStrictEqual(L.filterAirports(airports, "fuk").map(a => a.code), ["FUK"]);
assert.deepStrictEqual(L.filterAirports(airports, "福岡").map(a => a.code), ["FUK"]);
assert.deepStrictEqual(L.filterAirports(airports, "KANSAI").map(a => a.code), ["KIX"]);
assert.deepStrictEqual(L.filterAirports(airports, "羅馬").map(a => a.code), ["FCO"]);
assert.deepStrictEqual(L.filterAirports(airports, "fuk 福岡").map(a => a.code), ["FUK"]);
assert.deepStrictEqual(L.filterAirports(airports, "日本").map(a => a.code), ["FUK", "KIX"]);
assert.deepStrictEqual(L.filterAirports(airports, "義大利").map(a => a.code), ["FCO"]);
assert.deepStrictEqual(L.filterAirports(airports, "日本 福岡").map(a => a.code), ["FUK"]);
assert.deepStrictEqual(L.filterAirports(airports, "義大利 羅馬").map(a => a.code), ["FCO"]);
const countryAirports = [
  ...airports,
  { code: "FRA", zh: "法蘭克福機場", en: "Frankfurt Airport", country: "德國" },
  { code: "LAS", zh: "拉斯維加斯哈里·瑞德國際機場", en: "Harry Reid International Airport", country: "美國" },
];
assert.deepStrictEqual(
  L.filterAirports(countryAirports, "德國").map(a => a.code),
  ["FRA", "LAS"]
);
assert.strictEqual(L.filterAirports(airports, "").length, 3);
assert.strictEqual(L.filterAirports(airports, "zzz").length, 0);

assert.strictEqual(
  L.formatAirportLabel(airports[0]),
  "日本・福岡機場（FUK）"
);
assert.strictEqual(
  L.formatAirportLabel({ code: "xyz", zh: "測試機場", en: null, country: "" }),
  "測試機場（XYZ）"
);
assert.strictEqual(L.formatAirportLabel({ code: "XYZ" }), "XYZ");
assert.strictEqual(L.formatAirportLabel(null), "");
assert.strictEqual(
  L.airportLabelForCode(airports, "kix"),
  "日本・關西國際機場（KIX）"
);
assert.strictEqual(L.airportLabelForCode(airports, "XYZ"), "XYZ");
assert.strictEqual(L.airportLabelForCode(airports, "KUL"), "KUL");
assert.strictEqual(L.resolveDestinationCode("KUL", airports), "KUL");
assert.strictEqual(L.resolveDestinationCode(" kix "), "KIX");
assert.strictEqual(
  L.resolveDestinationCode("日本・關西國際機場（KIX）", airports),
  "KIX"
);
assert.strictEqual(
  L.resolveDestinationCode("日本・關西國際機場（KIX）"),
  "日本・關西國際機場（KIX）"
);
assert.strictEqual(L.resolveDestinationCode("測試(KIX)"), "測試(KIX)");
assert.strictEqual(L.resolveDestinationCode("foo(KIX)", airports), "FOO(KIX)");
assert.strictEqual(
  L.resolveDestinationCode("日本・福岡機場（TPE）", airports),
  "日本・福岡機場（TPE）"
);
assert.strictEqual(L.resolveDestinationCode(""), "");
assert.strictEqual(L.resolveDestinationCode(null), "");
assert.strictEqual(
  L.draftsEqual(
    { destination: "日本・關西國際機場（KIX）", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: "" },
    { destination: "KIX", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: "" },
    airports
  ),
  true
);
assert.strictEqual(
  L.normalizeDraft(
    { destination: " 日本・關西國際機場（KIX） " },
    airports
  ).destination,
  "KIX"
);

assert.strictEqual(L.resolveAirlineName({code:"CI", zh:"中華航空", en:"China Airlines"}), "中華航空");
assert.strictEqual(L.resolveAirlineName({code:"U2", zh:null, en:"easyJet"}), "easyJet");
assert.strictEqual(L.resolveAirlineName({code:"ZZ", zh:null, en:null}), "ZZ");
assert.strictEqual(L.formatAirlineLabel({code:"CI", zh:"中華航空", en:"China Airlines"}), "中華航空（CI）");
assert.strictEqual(L.formatAirlineLabel({code:"U2", zh:null, en:"easyJet"}), "easyJet（U2）");
assert.strictEqual(L.formatAirlineLabel({code:"ZZ", zh:null, en:null}), "ZZ");

const airlineCatalog = [
  { code: "CI", zh: "中華航空", en: "China Airlines" },
  { code: "BR", zh: "長榮航空", en: "EVA Air" },
  { code: "U2", zh: null, en: "easyJet" },
];
assert.deepStrictEqual(L.filterAirlines(airlineCatalog, "br").map(a => a.code), ["BR"]);
assert.deepStrictEqual(L.filterAirlines(airlineCatalog, "中華").map(a => a.code), ["CI"]);
assert.deepStrictEqual(L.filterAirlines(airlineCatalog, "easyjet").map(a => a.code), ["U2"]);
assert.deepStrictEqual(L.filterAirlines(airlineCatalog, "長榮 eva").map(a => a.code), ["BR"]);
assert.strictEqual(L.filterAirlines(airlineCatalog, "").length, 3);
assert.strictEqual(L.filterAirlines(airlineCatalog, "zzz").length, 0);
assert.deepStrictEqual(
  L.airlineEntries(airlineCatalog, ["ZZ", "CI"]).map(a => a.code),
  ["CI", "BR", "U2", "ZZ"]
);
assert.strictEqual(L.normalizeAirlineCodeInput(" 9c "), "9C");
assert.strictEqual(L.isValidAirlineCode("9C"), true);
assert.strictEqual(L.isValidAirlineCode("C"), false);
assert.strictEqual(L.isValidAirlineCode("C1X"), false);
assert.strictEqual(L.isValidAirlineCode("!!"), false);

assert.strictEqual(
  L.draftsEqual(
    { destination: " fuk ", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI", "BR"], notifyEnabled: false, notifyTime: "" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["BR", "CI"], notifyEnabled: false, notifyTime: "" }
  ),
  true
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: "9:00" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: "" }
  ),
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: " 10:00 " },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: "10:00" }
  ),
  true
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: true, notifyTime: "09:00" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: true, notifyTime: "09:00" }
  ),
  true
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: true, notifyTime: "09:00" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: true, notifyTime: "10:00" }
  ),
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: true, notifyTime: "09:00" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], notifyEnabled: false, notifyTime: "09:00" }
  ),
  false
);

assert.strictEqual(
  L.normalizeDraft(
    { airlines: ["ci"], limitAirlines: true },
    airports
  ).limitAirlines,
  true
);
assert.strictEqual(
  L.normalizeDraft({ airlines: ["ci"] }, airports).limitAirlines,
  true
);
assert.strictEqual(
  L.normalizeDraft({ airlines: [] }, airports).limitAirlines,
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], limitAirlines: true, notifyEnabled: false, notifyTime: "" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], limitAirlines: false, notifyEnabled: false, notifyTime: "" }
  ),
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], limitAirlines: false, notifyEnabled: false, notifyTime: "" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: [], limitAirlines: false, notifyEnabled: false, notifyTime: "" }
  ),
  true
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["CI"], limitAirlines: true, notifyEnabled: false, notifyTime: "" },
    { destination: "FUK", dateStart: "2027-02-08", dateEnd: "2027-02-15", airlines: ["BR"], limitAirlines: true, notifyEnabled: false, notifyTime: "" }
  ),
  false
);

assert.strictEqual(L.isValidNotifyTime("00:00"), true);
assert.strictEqual(L.isValidNotifyTime("23:59"), true);
assert.strictEqual(L.isValidNotifyTime("9:00"), false);
assert.strictEqual(L.isValidNotifyTime("24:00"), false);
assert.strictEqual(L.isValidNotifyTime("23:60"), false);

assert.strictEqual(L.formatDuration(210), "3 小時 30 分");
assert.strictEqual(L.formatDuration(120), "2 小時");
assert.strictEqual(L.formatDuration(45), "45 分");
assert.strictEqual(L.formatFlightTime("08:30:00"), "08:30");
assert.strictEqual(L.formatFlightTime("12:00:00"), "12:00");
assert.strictEqual(L.formatFlightTime("00:00:00"), "00:00");
assert.strictEqual(L.formatFlightTime("00:05:00"), "00:05");
assert.strictEqual(L.formatFlightTime("23:59:00"), "23:59");
assert.strictEqual(L.formatFlightTime("08:30"), "08:30");
assert.strictEqual(L.formatFlightTime("08:30:00.123456"), "08:30");
assert.strictEqual(L.formatFlightTime(" 08:30:00 "), "08:30");
assert.strictEqual(L.formatFlightTime(""), "");
assert.strictEqual(L.formatFlightTime("   "), "");
assert.strictEqual(L.formatFlightTime(null), "");
assert.strictEqual(L.formatFlightTime(undefined), "");
assert.strictEqual(L.formatFlightTime(830), "");
assert.strictEqual(L.formatFlightTime("not-a-time"), "not-a-time");
assert.strictEqual(L.formatFlightTime("8:30:00"), "8:30:00");
assert.strictEqual(L.formatFlightTime("24:00:00"), "24:00:00");
assert.strictEqual(L.formatFlightTime("08:60:00"), "08:60:00");
assert.strictEqual(L.formatFlightTime("08:30abc"), "08:30abc");
assert.strictEqual(
  L.formatReturnLine({
    return_date: "2027-02-13",
    return_departure_time: "14:00:00",
    return_arrival_time: "16:00:00",
    return_duration_minutes: 120,
  }),
  "回程 2027-02-13｜14:00–16:00（2 小時）"
);
assert.strictEqual(
  L.formatReturnLine({
    return_date: "2027-01-06",
    return_departure_time: "00:05:00",
    return_arrival_time: "23:59:00",
    return_duration_minutes: 45,
  }),
  "回程 2027-01-06｜00:05–23:59（45 分）"
);
assert.strictEqual(
  L.formatReturnLine({ return_date: "2027-02-13" }),
  "回程 2027-02-13"
);
assert.strictEqual(
  L.formatReturnLine({
    return_date: "2027-02-13",
    return_departure_time: null,
    return_arrival_time: null,
    return_duration_minutes: null,
  }),
  "回程 2027-02-13"
);
assert.strictEqual(
  L.formatReturnLine({
    return_date: "2027-02-13",
    return_departure_time: "14:00:00",
    return_arrival_time: "16:00:00",
  }),
  "回程 2027-02-13"
);
for (const badDuration of [null, undefined, "", -1, 0, 0.5, NaN, Infinity, "120"]) {
  assert.strictEqual(
    L.formatReturnLine({
      return_date: "2027-02-13",
      return_departure_time: "14:00:00",
      return_arrival_time: "16:00:00",
      return_duration_minutes: badDuration,
    }),
    "回程 2027-02-13",
    `invalid return duration ${String(badDuration)}`
  );
}
for (const badTime of [null, undefined, "", "not-a-time", "8:30:00", "24:00:00"]) {
  assert.strictEqual(
    L.formatReturnLine({
      return_date: "2027-02-13",
      return_departure_time: badTime,
      return_arrival_time: "16:00:00",
      return_duration_minutes: 120,
    }),
    "回程 2027-02-13",
    `invalid return departure ${String(badTime)}`
  );
}
assert.strictEqual(L.formatReturnLine(null), "");
assert.strictEqual(L.formatReturnLine({}), "");
assert.strictEqual(L.formatReturnLine({ return_date: "" }), "");
assert.strictEqual(L.formatReturnLine({ return_date: "   " }), "");
assert.strictEqual(L.formatReturnLine({ return_date: null }), "");
assert.strictEqual(
  L.formatReturnLine({
    return_departure_time: "14:00:00",
    return_arrival_time: "16:00:00",
    return_duration_minutes: 120,
  }),
  ""
);
assert.strictEqual(L.formatPriceTwd(16780), "NT$16,780");
assert.strictEqual(L.formatPriceTwd(1234567), "NT$1,234,567");

assert.strictEqual(L.safeHttpUrl("https://www.google.com/travel/flights?x=1"), "https://www.google.com/travel/flights?x=1");
assert.strictEqual(L.safeHttpUrl("http://example.test/a"), "http://example.test/a");
assert.strictEqual(L.safeHttpUrl("javascript:alert(1)"), null);
assert.strictEqual(L.safeHttpUrl("data:text/html,hi"), null);
assert.strictEqual(L.safeHttpUrl("not a url"), null);
assert.strictEqual(L.safeHttpUrl(""), null);

assert.strictEqual(
  L.offerAirlineLabel({airline:"台灣虎航", airline_code:"IT"}, []),
  "台灣虎航（IT）"
);
assert.strictEqual(
  L.offerAirlineLabel({airline:"", airline_code:"CI"}, [{code:"CI", zh:"中華航空", en:"China Airlines"}]),
  "中華航空（CI）"
);
assert.strictEqual(
  L.offerAirlineLabel({airline:"", airline_code:"ZZ"}, []),
  "ZZ"
);
assert.strictEqual(
  L.offerAirlineLabel({airline:"全日空航空", airline_code:"NH"}, []),
  "全日空航空（NH）"
);
assert.deepStrictEqual(
  L.airlineTagParts("承攬：長榮航空"),
  {prefix:"承攬", detail:"：長榮航空"}
);
assert.deepStrictEqual(
  L.airlineTagParts("承攬"),
  {prefix:"承攬", detail:""}
);
assert.deepStrictEqual(
  L.airlineTagParts("其他：值"),
  {prefix:"其他", detail:"：值"}
);
assert.strictEqual(L.airlineTagParts(""), null);
assert.strictEqual(L.airlineTagParts("   "), null);
assert.strictEqual(L.airlineTagParts(null), null);
assert.strictEqual(L.CODESHARE_COMPACT_TAG_TEXT, "承攬");
assert.strictEqual(L.transferTagText(0), "");
assert.strictEqual(L.transferTagText(1), "轉機 1 次");
assert.strictEqual(L.transferTagText(2), "轉機 2 次");
assert.strictEqual(L.transferTagText(3), "轉機 3 次");
assert.strictEqual(L.transferTagText(-1), "");
assert.strictEqual(L.transferTagText(1.5), "");
assert.strictEqual(L.transferTagText("2"), "");
assert.strictEqual(L.transferTagText(null), "");
assert.strictEqual(L.isValidMaxStops(""), true);
assert.strictEqual(L.isValidMaxStops("0"), true);
assert.strictEqual(L.isValidMaxStops("1"), true);
assert.strictEqual(L.isValidMaxStops("2"), true);
assert.strictEqual(L.isValidMaxStops("3"), false);
assert.strictEqual(L.isValidMaxStops(1), false);
assert.strictEqual(L.isValidMaxStops(null), false);
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK", maxStops: "2" }, airports).maxStops,
  "2"
);
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK", maxStops: null }, airports).maxStops,
  ""
);
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK", maxStops: "9" }, airports).maxStops,
  ""
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", maxStops: "1" },
    { destination: "FUK", maxStops: "2" },
    airports
  ),
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", maxStops: null },
    { destination: "FUK" },
    airports
  ),
  true
);
assert.strictEqual(L.MAX_RESULT_OFFERS, 25);
assert.deepStrictEqual(L.PUSH_RESULT_LIMIT_VALUES, ["5", "10", "15", "20", "25"]);
assert.strictEqual(L.DEFAULT_PUSH_RESULT_LIMIT, "5");
for (const value of ["5", "10", "15", "20", "25"]) {
  assert.strictEqual(L.isValidPushResultLimit(value), true);
}
for (const value of ["", "0", "1", "30", 5, null]) {
  assert.strictEqual(L.isValidPushResultLimit(value), false);
}
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK" }, airports).resultLimit,
  "5"
);
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK", resultLimit: "25" }, airports).resultLimit,
  "25"
);
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK", resultLimit: "20" }, airports).resultLimit,
  "20"
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", resultLimit: "5" },
    { destination: "FUK", resultLimit: "25" },
    airports
  ),
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", resultLimit: "5" },
    { destination: "FUK" },
    airports
  ),
  true
);
assert.deepStrictEqual(Array.from(L.SOURCES), ["skyscanner", "google"]);
assert.strictEqual(L.DEFAULT_SOURCE, "skyscanner");
assert.strictEqual(L.normalizeSource(" Skyscanner "), "skyscanner");
assert.strictEqual(L.normalizeSource("GOOGLE"), "google");
assert.strictEqual(L.normalizeSource("kiwi"), "");
assert.strictEqual(L.normalizeSource(null), "");
assert.strictEqual(L.isValidSource("skyscanner"), true);
assert.strictEqual(L.isValidSource(""), false);
assert.strictEqual(L.offerSourceLabel("Skyscanner"), "Skyscanner");
assert.strictEqual(L.offerSourceLabel("  "), "Google Flights");
assert.strictEqual(L.offerSourceLabel(null), "Google Flights");
assert.strictEqual(L.normalizeDraft({ destination: "FUK" }, airports).source, "skyscanner");
assert.strictEqual(
  L.normalizeDraft({ destination: "FUK", source: " SKYSCANNER " }, airports).source,
  "skyscanner"
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", source: "google" },
    { destination: "FUK", source: "skyscanner" },
    airports
  ),
  false
);
assert.strictEqual(
  L.draftsEqual(
    { destination: "FUK", source: " Skyscanner " },
    { destination: "FUK", source: "skyscanner" },
    airports
  ),
  true
);
console.log("OK");
"""
        result = subprocess.run(
            [node, "-e", script, str(LOGIC_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("OK", result.stdout)

    def test_settings_page_template_avoids_html_injection_apis(self) -> None:
        html = (ROOT / "travelbot" / "web" / "settings.html").read_text(
            encoding="utf-8"
        )
        script = (ROOT / "travelbot" / "web" / "settings.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("<!-- INLINE_SETTINGS_STYLE -->", html)
        self.assertIn("<!-- INLINE_SETTINGS_SCRIPT -->", html)
        self.assertIn('id="bootStatus"', html)
        self.assertIn('id="applySettingsButton"', html)
        self.assertIn('id="revertSettingsButton"', html)
        self.assertIn('id="airlineDropdownButton"', html)
        self.assertIn('id="airlinePanel"', html)
        self.assertIn('id="limitAirlinesCheckbox"', html)
        self.assertIn('id="airlineFilterSection" hidden', html)
        self.assertIn("僅限特定航空", html)
        self.assertIn("機票來源", html)
        self.assertIn('<option value="google">Google Flights</option>', html)
        self.assertIn('<option value="skyscanner" selected>Skyscanner</option>', html)
        self.assertLess(
            html.index('<option value="skyscanner"'), html.index('<option value="google"')
        )
        search_start = html.index(
            '<section class="card" aria-labelledby="search-heading">'
        )
        search_end = html.index("</section>", search_start)
        search_html = html[search_start:search_end]
        source_pos = search_html.index('id="source"')
        self.assertGreater(source_pos, search_html.index("</fieldset>"))
        source_field_start = search_html.rfind('<div class="field">', 0, source_pos)
        source_field_end = search_html.index("</div>", source_pos) + len("</div>")
        source_field = search_html[source_field_start:source_field_end]
        self.assertIn('id="source"', source_field)
        self.assertIn('<label for="source">機票來源</label>', source_field)
        self.assertNotIn("<p", source_field)
        self.assertNotIn("hint", source_field)
        self.assertNotIn("用於立即查詢", html)
        self.assertIn('id="maxStops"', html)
        self.assertIn("轉機次數上限", html)
        self.assertIn('<option value="">不限航班</option>', html)
        self.assertIn('<option value="0">直飛</option>', html)
        self.assertIn('<option value="1">最多轉機 1 次</option>', html)
        self.assertIn('<option value="2">最多轉機 2 次</option>', html)
        result_pos = search_html.index('id="resultLimit"')
        self.assertGreater(result_pos, source_pos)
        self.assertIn('<label for="resultLimit">回傳筆數</label>', search_html)
        self.assertIn(
            "適用每日推播、LINE／Telegram 立即查詢與設定頁查詢；每則訊息最多 5 筆。",
            search_html,
        )
        notify_start = html.index('aria-labelledby="notify-heading"')
        notify_end = html.index("</section>", notify_start)
        notify_html = html[notify_start:notify_end]
        self.assertNotIn('id="resultLimit"', notify_html)
        self.assertNotIn("回傳筆數", notify_html)
        self.assertNotIn("僅影響每日自動推播", html)
        for value in ("5", "10", "15", "20", "25"):
            self.assertIn(f'<option value="{value}">{value} 筆</option>', html)
        self.assertIn('id="destinationClearButton"', html)
        self.assertIn('aria-label="清除目的地"', html)
        self.assertIn(
            'placeholder="輸入代碼、國家、中文或英文搜尋"', html
        )
        self.assertNotIn("autofocus", html)
        parser = _ElementAncestors()
        parser.feed(html)
        self.assertIn(
            "destinationCombo",
            parser.ancestors.get("destinationClearButton", []),
        )
        self.assertIn(
            "airlineFilterSection",
            parser.ancestors.get("airlineDropdownButton", []),
        )
        self.assertNotIn(
            "airlineFilterSection",
            parser.ancestors.get("limitAirlinesCheckbox", []),
        )
        self.assertIn(">還原變更<", html)
        self.assertIn("表單最下方「套用」", html)
        self.assertIn('type="date"', html)
        self.assertNotIn("inputmode", html)
        self.assertNotIn('maxlength="2"', html)
        self.assertNotIn("resetSettingsButton", html)
        self.assertNotIn("resetAirlinesButton", html)
        self.assertNotIn("destinationApply", html)
        self.assertNotIn("/api/line-web/reset", script)
        self.assertNotIn("/settings/destination", script)
        self.assertNotIn("/settings/dates", script)
        self.assertNotIn("/settings/airlines", script)
        self.assertNotIn("/api/line-web/notify", script)
        self.assertNotIn("/airlines/reset", script)
        self.assertNotIn("innerHTML", script)
        self.assertNotIn("eval(", script)
        self.assertNotIn("focus()", script)
        self.assertIn("ngrok-skip-browser-warning", script)
        self.assertIn("toastError", script)
        self.assertIn("toastSuccess", script)
        self.assertIn("設定已套用。", script)
        self.assertIn("有尚未套用的變更", script)


if __name__ == "__main__":
    unittest.main()
