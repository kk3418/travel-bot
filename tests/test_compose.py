"""Unit tests for the shared tail-degradation pagination helper.

The fit functions of both channels are injected, so these tests pin the
algorithm itself: page walking, tail popping, the cheapest-first-prefix
guarantee, dropped accounting and the max_pages guard — independent of
the LINE/Telegram constants.
"""

from __future__ import annotations

import unittest

from travelbot.bot.compose import paginate_with_tail_degradation


def weight_fits(limit: int):
    """A fit check that accepts a page only if its total weight fits."""

    def fits(page: tuple[int, ...]) -> bool:
        return sum(page) <= limit

    return fits


class PaginateTailDegradationTests(unittest.TestCase):
    def test_empty_input_yields_no_pages_and_no_drops(self) -> None:
        pages, dropped = paginate_with_tail_degradation(
            (), per_page=5, max_pages=4, page_fits=weight_fits(100)
        )
        self.assertEqual(pages, [])
        self.assertEqual(dropped, 0)

    def test_all_fitting_items_split_into_full_pages(self) -> None:
        pages, dropped = paginate_with_tail_degradation(
            tuple(range(1, 11)),
            per_page=5,
            max_pages=4,
            page_fits=weight_fits(100),
        )
        self.assertEqual(pages, [(1, 2, 3, 4, 5), (6, 7, 8, 9, 10)])
        self.assertEqual(dropped, 0)

    def test_last_half_page_is_kept_without_drops(self) -> None:
        pages, dropped = paginate_with_tail_degradation(
            tuple(range(1, 8)),
            per_page=5,
            max_pages=4,
            page_fits=weight_fits(100),
        )
        self.assertEqual(pages, [(1, 2, 3, 4, 5), (6, 7)])
        self.assertEqual(dropped, 0)

    def test_first_page_degradation_pops_tail_and_stops(self) -> None:
        # Page [1..5] sums to 15; popping 5 and 4 leaves [1, 2, 3] which
        # fits limit 9. Degradation stops pagination: popped 2 plus the
        # 5 never-walked items all count as dropped, and the result stays
        # a cheapest-first prefix of the input.
        pages, dropped = paginate_with_tail_degradation(
            tuple(range(1, 11)),
            per_page=5,
            max_pages=4,
            page_fits=weight_fits(9),
        )
        self.assertEqual(pages, [(1, 2, 3)])
        self.assertEqual(dropped, 7)

    def test_page_degraded_to_empty_drops_everything(self) -> None:
        # Nothing fits even alone, so the first page pops to empty: no
        # page is emitted and every item counts as dropped.
        pages, dropped = paginate_with_tail_degradation(
            tuple(range(1, 11)),
            per_page=5,
            max_pages=4,
            page_fits=weight_fits(0),
        )
        self.assertEqual(pages, [])
        self.assertEqual(dropped, 10)

    def test_max_pages_guard_leaves_remainder_uncounted(self) -> None:
        # Both channel callers pre-slice their input so the guard never
        # triggers; pin the historical semantics anyway: items beyond
        # max_pages are excluded but not counted as dropped.
        pages, dropped = paginate_with_tail_degradation(
            tuple(range(1, 13)),
            per_page=5,
            max_pages=2,
            page_fits=weight_fits(100),
        )
        self.assertEqual(pages, [(1, 2, 3, 4, 5), (6, 7, 8, 9, 10)])
        self.assertEqual(dropped, 0)

    def test_single_item_page_can_degrade_to_nothing(self) -> None:
        pages, dropped = paginate_with_tail_degradation(
            (7,),
            per_page=5,
            max_pages=4,
            page_fits=weight_fits(3),
        )
        self.assertEqual(pages, [])
        self.assertEqual(dropped, 1)

    def test_result_is_always_a_cheapest_first_prefix(self) -> None:
        items = tuple(range(1, 11))
        pages, _ = paginate_with_tail_degradation(
            items,
            per_page=5,
            max_pages=4,
            page_fits=weight_fits(9),
        )
        flattened = [item for page in pages for item in page]
        self.assertEqual(flattened, list(items[: len(flattened)]))

    def test_degrade_item_keeps_all_items_when_degraded_page_fits(self) -> None:
        # Full items weigh 2 each; degraded items weigh 1 each.
        def full_fits(page: tuple[str, ...]) -> bool:
            return sum(len(item) for item in page) <= 6

        pages, dropped = paginate_with_tail_degradation(
            ("aa", "aa", "aa", "aa"),
            per_page=5,
            max_pages=4,
            page_fits=full_fits,
            degrade_item=lambda item: item[0],
        )
        self.assertEqual(pages, [("a", "a", "a", "a")])
        self.assertEqual(dropped, 0)

    def test_degrade_item_falls_back_to_tail_drop_when_still_overflowing(
        self,
    ) -> None:
        def fits(page: tuple[str, ...]) -> bool:
            return sum(len(item) for item in page) <= 2

        pages, dropped = paginate_with_tail_degradation(
            ("aaaa", "bbbb", "cccc"),
            per_page=3,
            max_pages=4,
            page_fits=fits,
            degrade_item=lambda item: item[:1],
        )
        self.assertEqual(pages, [("a", "b")])
        self.assertEqual(dropped, 1)

    def test_exact_fit_boundary_is_a_full_page(self) -> None:
        # A page that fits exactly at the limit stays intact.
        pages, dropped = paginate_with_tail_degradation(
            (4, 5),
            per_page=2,
            max_pages=4,
            page_fits=weight_fits(9),
        )
        self.assertEqual(pages, [(4, 5)])
        self.assertEqual(dropped, 0)


if __name__ == "__main__":
    unittest.main()
