"""Google Flights ``tfs`` query encoding/decoding without third-party scrapers.

The wire format is a small subset of Google's internal ``Info`` protobuf:
round-trip FlightData legs with date/airports/optional max_stops, economy
seat, one adult passenger, and round-trip mode.  The bytes intentionally match
the previously observed Google Flights query format so existing booking URLs
and query semantics stay unchanged.
"""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import date

QUERY_LANGUAGE = "zh-TW"
QUERY_CURRENCY = "TWD"
SEAT_ECONOMY = 1
TRIP_ROUND_TRIP = 1
PASSENGER_ADULT = 1


@dataclass(frozen=True)
class FlightLegQuery:
    date: date
    from_airport: str
    to_airport: str
    max_stops: int | None = None
    airlines: tuple[str, ...] = ()


@dataclass(frozen=True)
class GoogleFlightsQuery:
    legs: tuple[FlightLegQuery, ...]
    language: str = QUERY_LANGUAGE
    currency: str = QUERY_CURRENCY
    seat: int = SEAT_ECONOMY
    trip: int = TRIP_ROUND_TRIP
    passengers: tuple[int, ...] = (PASSENGER_ADULT,)

    def to_bytes(self) -> bytes:
        return encode_query(self)

    def to_str(self) -> str:
        return b64encode(self.to_bytes()).decode("ascii")

    def params(self) -> dict[str, str]:
        return {
            "tfs": self.to_str(),
            "hl": self.language,
            "curr": self.currency,
        }

    def url(self) -> str:
        return (
            "https://www.google.com/travel/flights/search?tfs="
            + self.to_str()
            + "&hl="
            + self.language
            + "&curr="
            + self.currency
        )


@dataclass(frozen=True)
class DecodedFlightLeg:
    date: str | None
    from_airport: str | None
    to_airport: str | None
    max_stops: int | None
    airlines: tuple[str, ...]


@dataclass(frozen=True)
class DecodedQuery:
    legs: tuple[DecodedFlightLeg, ...]
    seat: int | None
    trip: int | None
    passengers: tuple[int, ...]


def _varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _tag(field: int, wire_type: int) -> bytes:
    return _varint((field << 3) | wire_type)


def _varint_field(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _bytes_field(field: int, value: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(value)) + value


def _string_field(field: int, value: str) -> bytes:
    return _bytes_field(field, value.encode("utf-8"))


def _airport_message(code: str) -> bytes:
    return _string_field(2, code)


def _flight_data_message(leg: FlightLegQuery) -> bytes:
    parts: list[bytes] = [
        _string_field(2, leg.date.isoformat()),
    ]
    if leg.max_stops is not None:
        parts.append(_varint_field(5, leg.max_stops))
    for code in leg.airlines:
        parts.append(_string_field(6, code))
    parts.append(_bytes_field(13, _airport_message(leg.from_airport)))
    parts.append(_bytes_field(14, _airport_message(leg.to_airport)))
    return b"".join(parts)


def encode_query(query: GoogleFlightsQuery) -> bytes:
    parts: list[bytes] = []
    for leg in query.legs:
        parts.append(_bytes_field(3, _flight_data_message(leg)))
    if query.passengers:
        packed = b"".join(_varint(passenger) for passenger in query.passengers)
        parts.append(_bytes_field(8, packed))
    if query.seat:
        parts.append(_varint_field(9, query.seat))
    if query.trip:
        parts.append(_varint_field(19, query.trip))
    return b"".join(parts)


def _read_varint(data: bytes, position: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while position < len(data):
        byte = data[position]
        position += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, position
        shift += 7
        if shift > 64:
            break
    raise ValueError("Malformed protobuf varint.")


def _iter_fields(data: bytes):
    position = 0
    while position < len(data):
        tag, position = _read_varint(data, position)
        field = tag >> 3
        wire_type = tag & 0x07
        if field <= 0:
            raise ValueError("Malformed protobuf field tag.")
        if wire_type == 0:
            value, position = _read_varint(data, position)
            yield field, wire_type, value
        elif wire_type == 1:
            if position + 8 > len(data):
                raise ValueError("Truncated fixed64 field.")
            yield field, wire_type, data[position : position + 8]
            position += 8
        elif wire_type == 2:
            length, position = _read_varint(data, position)
            if position + length > len(data):
                raise ValueError("Truncated length-delimited field.")
            yield field, wire_type, data[position : position + length]
            position += length
        elif wire_type == 5:
            if position + 4 > len(data):
                raise ValueError("Truncated fixed32 field.")
            yield field, wire_type, data[position : position + 4]
            position += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}.")


def _decode_nested_string(data: bytes, field_number: int = 2) -> str | None:
    for field, wire_type, value in _iter_fields(data):
        if field == field_number and wire_type == 2 and isinstance(value, bytes):
            return value.decode("utf-8")
    return None


def _decode_flight_leg(data: bytes) -> DecodedFlightLeg:
    leg_date: str | None = None
    from_airport: str | None = None
    to_airport: str | None = None
    max_stops: int | None = None
    airlines: list[str] = []
    for field, wire_type, value in _iter_fields(data):
        if field == 2 and wire_type == 2 and isinstance(value, bytes):
            leg_date = value.decode("utf-8")
        elif field == 5 and wire_type == 0 and isinstance(value, int):
            max_stops = value
        elif field == 6 and wire_type == 2 and isinstance(value, bytes):
            airlines.append(value.decode("utf-8"))
        elif field == 13 and wire_type == 2 and isinstance(value, bytes):
            from_airport = _decode_nested_string(value)
        elif field == 14 and wire_type == 2 and isinstance(value, bytes):
            to_airport = _decode_nested_string(value)
    return DecodedFlightLeg(
        date=leg_date,
        from_airport=from_airport,
        to_airport=to_airport,
        max_stops=max_stops,
        airlines=tuple(airlines),
    )


def decode_tfs(tfs: str) -> DecodedQuery:
    raw = b64decode(tfs)
    legs: list[DecodedFlightLeg] = []
    seat: int | None = None
    trip: int | None = None
    passengers: list[int] = []
    for field, wire_type, value in _iter_fields(raw):
        if field == 3 and wire_type == 2 and isinstance(value, bytes):
            legs.append(_decode_flight_leg(value))
        elif field == 8:
            if wire_type == 0 and isinstance(value, int):
                passengers.append(value)
            elif wire_type == 2 and isinstance(value, bytes):
                position = 0
                while position < len(value):
                    passenger, position = _read_varint(value, position)
                    passengers.append(passenger)
        elif field == 9 and wire_type == 0 and isinstance(value, int):
            seat = value
        elif field == 19 and wire_type == 0 and isinstance(value, int):
            trip = value
    return DecodedQuery(
        legs=tuple(legs),
        seat=seat,
        trip=trip,
        passengers=tuple(passengers),
    )


def decode_query(query: GoogleFlightsQuery) -> DecodedQuery:
    return decode_tfs(query.params()["tfs"])
