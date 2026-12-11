LINE_MAX_TEXT_UNITS = 5000
LINE_MAX_MESSAGE_OBJECTS = 5
# Application-level outgoing-message cap checked before delivery. What to do
# when a query exceeds it is deliberately undecided; the check point exists so
# a policy can be attached later without re-plumbing both send paths.
MAX_OUTGOING_MESSAGES = 10


def utf16_code_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2
