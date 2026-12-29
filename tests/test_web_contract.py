"""JS↔Python contract tests for knowledge mirrored in the settings web app.

The web app keeps a client-side mirror of server-side rules: the
airport/airline/date/HH:MM validation patterns, the 25-offer display cap,
the transfer tag text, the duration formatter, the HH:MM flight-time
formatter and the return-leg line formatter. Each rule now has one
Python single source (travelbot.codes, bot.compose, bot.texts); these
tests evaluate the JS mirror with Node and lock behavioral equivalence on
sample matrices, rather than duplicating the values or the regex source
text. Both sides stay free to change representation as long as the
observable behavior on the samples agrees.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from datetime import date, time
from pathlib import Path
from types import SimpleNamespace

from travelbot.bot.compose import (
    MAX_COMPOSED_OFFERS,
    _format_duration,
    _format_time,
    format_return_line,
)
from travelbot.bot.texts import CODESHARE_COMPACT_TAG_TEXT, transfer_tag_text
from travelbot.criteria import (
    DEFAULT_PUSH_RESULT_LIMIT,
    PUSH_RESULT_LIMIT_VALUES,
)
from travelbot.codes import (
    AIRLINE_PATTERN,
    AIRPORT_PATTERN,
    DATE_PATTERN,
    NOTIFY_TIME_PATTERN,
)
from travelbot.sources import (
    DEFAULT_SOURCE,
    OFFER_SOURCE_FALLBACK_LABEL,
    SOURCE_LABELS,
    SUPPORTED_SOURCES,
    normalize_source,
)

ROOT = Path(__file__).resolve().parents[1]
LOGIC_JS = ROOT / "travelbot" / "web" / "logic.js"
SETTINGS_CSS = ROOT / "travelbot" / "web" / "settings.css"

# Samples stay inside the domain both sides actually serve: non-negative
# integer minutes for durations, and calendar-valid dates for the shape
# comparison (the JS parser additionally rejects impossible dates such as
# 2026-02-30, which the Python shape pattern intentionally does not).
DURATION_SAMPLES = (0, 1, 30, 45, 59, 60, 61, 90, 119, 120, 210, 359, 600, 1440, 1441)
FLIGHT_TIME_SAMPLES = (
    time(0, 0),
    time(0, 5),
    time(8, 30),
    time(8, 30, 45),
    time(12, 0),
    time(23, 59),
)
RETURN_LINE_SAMPLES = (
    {"return_date": "2027-02-13"},
    {
        "return_date": "2027-02-13",
        "return_departure_time": "14:00:00",
        "return_arrival_time": "16:00:00",
        "return_duration_minutes": 120,
    },
    {
        "return_date": "2027-01-06",
        "return_departure_time": "00:05:00",
        "return_arrival_time": "23:59:00",
        "return_duration_minutes": 45,
    },
    {
        "return_date": "2027-01-06",
        "return_departure_time": "14:00:00",
        "return_arrival_time": "16:00:00",
        "return_duration_minutes": None,
    },
    {
        "return_date": "2027-01-06",
        "return_departure_time": "14:00:00",
        "return_arrival_time": "16:00:00",
        "return_duration_minutes": 0,
    },
    {
        "return_date": "2027-01-06",
        "return_departure_time": None,
        "return_arrival_time": None,
        "return_duration_minutes": None,
    },
)


def _return_line_for_sample(sample: dict[str, object]) -> str:
    departure = sample.get("return_departure_time")
    arrival = sample.get("return_arrival_time")
    duration = sample.get("return_duration_minutes")
    return format_return_line(
        SimpleNamespace(
            return_date=date.fromisoformat(str(sample["return_date"])),
            return_departure_time=(
                time.fromisoformat(str(departure))
                if departure is not None
                else None
            ),
            return_arrival_time=(
                time.fromisoformat(str(arrival))
                if arrival is not None
                else None
            ),
            return_duration_minutes=(
                int(duration) if isinstance(duration, int) else None
            ),
        )
    )


AIRPORT_SAMPLES = ("TPE", "FUK", "KIX", "NRT", "", "tpe", "Tp", "TPEE", "T1", "123", "TPE ", "T-P")
AIRLINE_SAMPLES = ("CI", "BR", "JX", "5X", "", "ci", "C", "CIX", "C!", "一二")
DATE_SAMPLES = (
    "2027-02-08",
    "2026-12-31",
    "2027-02-13",
    "2026-02-28",
    "2027-2-8",
    "27-02-08",
    "2027/02/08",
    "2027-02-08x",
    "2027-02-08 ",
    "",
)
NOTIFY_TIME_SAMPLES = (
    "00:00",
    "09:30",
    "23:59",
    "9:30",
    "09:5",
    "24:00",
    "23:60",
    "09:30:00",
    "0930",
    "",
)

# Behavior-equivalence checks run in Node against the real logic.js
# module; the Python single-source values are injected as expectations.
CONTRACT_JS = r"""
assert.strictEqual(L.MAX_RESULT_OFFERS, expected.maxOffers,
  "offer cap mirror");
for (const [stops, text] of Object.entries(expected.transferTags)) {
  assert.strictEqual(L.transferTagText(Number(stops)), text,
    `transferTagText(${stops})`);
}
assert.strictEqual(L.isValidMaxStops(""), true, "max stops empty");
assert.strictEqual(L.isValidMaxStops("0"), true, "max stops 0");
assert.strictEqual(L.isValidMaxStops("1"), true, "max stops 1");
assert.strictEqual(L.isValidMaxStops("2"), true, "max stops 2");
assert.strictEqual(L.isValidMaxStops("3"), false, "max stops 3");
assert.strictEqual(L.DEFAULT_PUSH_RESULT_LIMIT, expected.defaultPushResultLimit,
  "default push result limit mirror");
assert.deepStrictEqual(Array.from(L.PUSH_RESULT_LIMIT_VALUES), expected.pushResultLimits,
  "push result limit values mirror");
for (const value of expected.pushResultLimits) {
  assert.strictEqual(L.isValidPushResultLimit(value), true,
    `valid push result limit ${value}`);
}
for (const value of ["", "0", "1", "30", "abc"]) {
  assert.strictEqual(L.isValidPushResultLimit(value), false,
    `invalid push result limit ${value}`);
}
assert.strictEqual(L.CODESHARE_COMPACT_TAG_TEXT, expected.codeshareCompactTag,
  "codeshare compact tag mirror");
assert.strictEqual(
  L.airlineTagParts(expected.codeshareFullTag).prefix,
  expected.codeshareCompactTag,
  "codeshare tag prefix mirror"
);
for (const [minutes, text] of Object.entries(expected.durations)) {
  assert.strictEqual(L.formatDuration(Number(minutes)), text,
    `formatDuration(${minutes})`);
}
for (const [sample, text] of Object.entries(expected.flightTimes)) {
  assert.strictEqual(L.formatFlightTime(sample), text,
    `formatFlightTime(${sample})`);
}
for (const [offer, text] of expected.returnLines) {
  assert.strictEqual(L.formatReturnLine(offer), text,
    `formatReturnLine(${JSON.stringify(offer)})`);
}
for (const [sample, valid] of Object.entries(expected.airports)) {
  assert.strictEqual(L.isValidAirportCode(sample), valid,
    `airport code ${JSON.stringify(sample)}`);
}
for (const [sample, valid] of Object.entries(expected.airlines)) {
  assert.strictEqual(L.isValidAirlineCode(sample), valid,
    `airline code ${JSON.stringify(sample)}`);
}
for (const [sample, valid] of Object.entries(expected.dates)) {
  assert.strictEqual(L.parseIsoDate(sample) !== null, valid,
    `date ${JSON.stringify(sample)}`);
}
for (const [sample, valid] of Object.entries(expected.notifyTimes)) {
  assert.strictEqual(L.isValidNotifyTime(sample), valid,
    `notify time ${JSON.stringify(sample)}`);
}
assert.deepStrictEqual(Array.from(L.SOURCES), expected.sources,
  "source enum mirror");
assert.strictEqual(L.DEFAULT_SOURCE, expected.defaultSource,
  "default source mirror");
assert.strictEqual(L.DEFAULT_SOURCE_LABEL, expected.defaultSourceLabel,
  "default source label mirror");
assert.strictEqual(L.OFFER_SOURCE_FALLBACK_LABEL, expected.offerSourceFallbackLabel,
  "offer source fallback label mirror");
for (const [sample, normalized] of Object.entries(expected.sourceNormalization)) {
  assert.strictEqual(L.normalizeSource(sample), normalized,
    `normalizeSource(${JSON.stringify(sample)})`);
  assert.strictEqual(L.isValidSource(sample), normalized !== "",
    `isValidSource(${JSON.stringify(sample)})`);
}
for (const [sample, label] of Object.entries(expected.offerSourceLabels)) {
  assert.strictEqual(L.offerSourceLabel(sample), label,
    `offerSourceLabel(${JSON.stringify(sample)})`);
}
console.log("OK");
"""


def _is_valid_source(value: object) -> bool:
    try:
        normalize_source(value)
    except ValueError:
        return False
    return True


class WebContractTests(unittest.TestCase):
    def test_js_mirror_matches_python_single_sources(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required for JS contract tests")
        expectations = {
            "maxOffers": MAX_COMPOSED_OFFERS,
            "defaultPushResultLimit": str(DEFAULT_PUSH_RESULT_LIMIT),
            "pushResultLimits": [str(value) for value in PUSH_RESULT_LIMIT_VALUES],
            "transferTags": {
                str(stops): transfer_tag_text(stops)
                for stops in (-1, 0, 1, 2, 3)
            },
            "codeshareCompactTag": CODESHARE_COMPACT_TAG_TEXT,
            "codeshareFullTag": f"{CODESHARE_COMPACT_TAG_TEXT}：長榮航空",
            "durations": {
                str(minutes): _format_duration(minutes)
                for minutes in DURATION_SAMPLES
            },
            "flightTimes": {
                sample.isoformat(): _format_time(sample)
                for sample in FLIGHT_TIME_SAMPLES
            },
            "returnLines": [
                [sample, _return_line_for_sample(sample)]
                for sample in RETURN_LINE_SAMPLES
            ],
            "airports": {
                sample: bool(AIRPORT_PATTERN.fullmatch(sample))
                for sample in AIRPORT_SAMPLES
            },
            "airlines": {
                sample: bool(AIRLINE_PATTERN.fullmatch(sample))
                for sample in AIRLINE_SAMPLES
            },
            "dates": {
                sample: bool(DATE_PATTERN.fullmatch(sample))
                for sample in DATE_SAMPLES
            },
            "notifyTimes": {
                sample: bool(NOTIFY_TIME_PATTERN.fullmatch(sample))
                for sample in NOTIFY_TIME_SAMPLES
            },
            "sources": list(SUPPORTED_SOURCES),
            "defaultSource": DEFAULT_SOURCE,
            "defaultSourceLabel": SOURCE_LABELS[DEFAULT_SOURCE],
            "offerSourceFallbackLabel": OFFER_SOURCE_FALLBACK_LABEL,
            "sourceNormalization": {
                sample: (
                    normalize_source(sample)
                    if _is_valid_source(sample)
                    else ""
                )
                for sample in (
                    "google",
                    "skyscanner",
                    " Skyscanner ",
                    "GOOGLE",
                    "kiwi",
                    "",
                    "   ",
                )
            },
            "offerSourceLabels": {
                "Google Flights": "Google Flights",
                "Skyscanner": "Skyscanner",
                "  Skyscanner  ": "Skyscanner",
                "": OFFER_SOURCE_FALLBACK_LABEL,
                "   ": OFFER_SOURCE_FALLBACK_LABEL,
            },
        }
        script = (
            "const assert = require('assert');\n"
            "const L = require(process.argv[1]);\n"
            f"const expected = {json.dumps(expectations, ensure_ascii=False)};\n"
            + CONTRACT_JS
        )
        result = subprocess.run(
            [node, "-e", script, str(LOGIC_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("OK", result.stdout)

    def test_web_settings_css_compacts_codeshare_tag_on_narrow_screens(
        self,
    ) -> None:
        css = SETTINGS_CSS.read_text(encoding="utf-8")
        media_start = css.find("@media (max-width: 520px)")
        self.assertNotEqual(media_start, -1)
        narrow_rules = css[media_start:]
        self.assertIn(".offer-tag-detail", narrow_rules)
        self.assertIn("display: none", narrow_rules)


if __name__ == "__main__":
    unittest.main()
