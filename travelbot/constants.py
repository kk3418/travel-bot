LINE_MAX_TEXT_UNITS = 5000
LINE_MAX_MESSAGE_OBJECTS = 5


def utf16_code_units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2
