LINE_MAX_TEXT_UNITS = 5000
LINE_MAX_MESSAGE_OBJECTS = 5
# LINE Flex Message limits (official reference): altText max 1,500 characters,
# carousel container JSON max 50 KB, URI-action uri max 10,000 characters.
LINE_MAX_ALT_TEXT_UNITS = 1500
LINE_MAX_FLEX_JSON_BYTES = 50 * 1024
LINE_MAX_URI_CHARS = 10_000
# A single carousel carries at most this many ticket pages. A destination
# with more deliverable combinations shows only its cheapest pages up to
# this cap; the rest are not displayed.
CAROUSEL_MAX_PAGES = 8
# Application-level outgoing-message cap checked before delivery. What to do
# when a query exceeds it is deliberately undecided; the check point exists so
# a policy can be attached later without re-plumbing both send paths.
MAX_OUTGOING_MESSAGES = 10


def utf16_code_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2
