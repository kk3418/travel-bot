from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SELF = Path(__file__).resolve()
OLD_SOURCE_MARKERS = (
    "tigerair",
    "daily-prices",
    "booking.tigerairtw.com",
    "api-cms.tigerairtw.com",
)


class RemovedTigerairSourceTests(unittest.TestCase):
    def test_no_tigerair_source_references_remain(self) -> None:
        for base in (ROOT / "travelbot", ROOT / "tests"):
            for path in base.rglob("*.py"):
                if path.resolve() == SELF:
                    continue
                text = path.read_text(encoding="utf-8").lower()
                for marker in OLD_SOURCE_MARKERS:
                    with self.subTest(path=path, marker=marker):
                        self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
