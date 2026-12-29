(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.TravelBotLogic = factory();
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
  const NOTIFY_TIME = /^([01][0-9]|2[0-3]):[0-5][0-9]$/;
  const AIRLINE_CODE = /^[A-Z0-9]{2}$/;
  const AIRPORT_CODE = /^[A-Z]{3}$/;
  // Mirrors the server's single-source composition cap
  // (bot.compose.MAX_COMPOSED_OFFERS), transfer tag helper
  // (bot.texts.transfer_tag_text) and max-stops select values; tests/
  // test_web_contract.py locks the two sides to equivalent behavior.
  const MAX_RESULT_OFFERS = 25;
  const MAX_STOPS_VALUES = ["", "0", "1", "2"];
  const PUSH_RESULT_LIMIT_VALUES = ["5", "10", "15", "20", "25"];
  const DEFAULT_PUSH_RESULT_LIMIT = "5";
  const SOURCES = ["skyscanner", "google"];
  const DEFAULT_SOURCE = "skyscanner";
  const DEFAULT_SOURCE_LABEL = "Skyscanner";
  const OFFER_SOURCE_FALLBACK_LABEL = "Google Flights";
  const CODESHARE_COMPACT_TAG_TEXT = "承攬";
  const AIRLINE_TAG_SEPARATOR = "：";

  function normalizeSource(value) {
    if (typeof value !== "string") return "";
    const normalized = value.trim().toLowerCase();
    return SOURCES.includes(normalized) ? normalized : "";
  }

  function isValidSource(value) {
    return normalizeSource(value) !== "";
  }

  function offerSourceLabel(value) {
    if (typeof value === "string" && value.trim()) return value.trim();
    return OFFER_SOURCE_FALLBACK_LABEL;
  }

  function transferTagText(stops) {
    if (typeof stops !== "number" || !Number.isInteger(stops) || stops < 1) {
      return "";
    }
    return `轉機 ${stops} 次`;
  }

  function isValidMaxStops(value) {
    return typeof value === "string" && MAX_STOPS_VALUES.includes(value);
  }

  function isValidPushResultLimit(value) {
    return (
      typeof value === "string" && PUSH_RESULT_LIMIT_VALUES.includes(value)
    );
  }

  function parseIsoDate(value) {
    if (typeof value !== "string" || !ISO_DATE.test(value)) return null;
    const parts = value.split("-").map(Number);
    const year = parts[0];
    const month = parts[1];
    const day = parts[2];
    const ms = Date.UTC(year, month - 1, day);
    const check = new Date(ms);
    if (
      check.getUTCFullYear() !== year ||
      check.getUTCMonth() !== month - 1 ||
      check.getUTCDate() !== day
    ) {
      return null;
    }
    return ms;
  }

  function formatIsoDate(ms) {
    if (!Number.isFinite(ms)) return null;
    const date = new Date(ms);
    const year = String(date.getUTCFullYear()).padStart(4, "0");
    const month = String(date.getUTCMonth() + 1).padStart(2, "0");
    const day = String(date.getUTCDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
  }

  function adjustReturnDate(startIso, previousEndIso) {
    const start = parseIsoDate(startIso);
    const fallback =
      typeof previousEndIso === "string" ? previousEndIso : "";
    if (start === null) return fallback;
    const previousEnd = parseIsoDate(previousEndIso);
    if (previousEnd === null) return fallback;
    if (previousEnd < start) return startIso;
    return previousEndIso;
  }

  function filterAirports(airports, query) {
    if (!Array.isArray(airports)) return [];
    const raw = typeof query === "string" ? query.trim().toLowerCase() : "";
    if (!raw) return airports.slice();
    const terms = raw.split(/\s+/).filter(Boolean);
    return airports.filter((airport) => {
      if (!airport || typeof airport !== "object") return false;
      const haystack = [airport.code, airport.zh, airport.en, airport.country]
        .filter((part) => typeof part === "string")
        .join(" ")
        .toLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
  }

  function formatAirportLabel(airport) {
    if (!airport || typeof airport !== "object") return "";
    const code =
      typeof airport.code === "string" ? airport.code.trim().toUpperCase() : "";
    if (!code) return "";
    const country =
      typeof airport.country === "string" ? airport.country.trim() : "";
    const name =
      typeof airport.zh === "string" && airport.zh.trim()
        ? airport.zh.trim()
        : typeof airport.en === "string" && airport.en.trim()
          ? airport.en.trim()
          : "";
    if (!name) return code;
    const displayName = country ? `${country}・${name}` : name;
    return `${displayName}（${code}）`;
  }

  function airportLabelForCode(airports, code) {
    const normalized =
      typeof code === "string" ? code.trim().toUpperCase() : "";
    if (!normalized) return "";
    if (Array.isArray(airports)) {
      const hit = airports.find(
        (airport) =>
          airport &&
          typeof airport === "object" &&
          typeof airport.code === "string" &&
          airport.code.trim().toUpperCase() === normalized
      );
      if (hit) return formatAirportLabel(hit);
    }
    return normalized;
  }

  function resolveDestinationCode(value, airports) {
    if (typeof value !== "string") return "";
    const trimmed = value.trim();
    if (!trimmed) return "";
    if (/^[A-Za-z]{3}$/.test(trimmed)) return trimmed.toUpperCase();
    if (Array.isArray(airports)) {
      const matched = airports.find(
        (airport) =>
          airport &&
          typeof airport === "object" &&
          formatAirportLabel(airport) === trimmed
      );
      if (matched && typeof matched.code === "string") {
        return matched.code.trim().toUpperCase();
      }
    }
    return trimmed.toUpperCase();
  }

  function filterAirlines(catalog, query) {    if (!Array.isArray(catalog)) return [];
    const raw = typeof query === "string" ? query.trim().toLowerCase() : "";
    if (!raw) return catalog.slice();
    const terms = raw.split(/\s+/).filter(Boolean);
    return catalog.filter((entry) => {
      if (!entry || typeof entry !== "object") return false;
      const haystack = [entry.code, entry.zh, entry.en]
        .filter((part) => typeof part === "string")
        .join(" ")
        .toLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
  }

  function airlineEntries(catalog, selected) {
    const base = Array.isArray(catalog)
      ? catalog
          .filter(
            (entry) =>
              entry &&
              typeof entry === "object" &&
              typeof entry.code === "string"
          )
          .map((entry) => ({
            code: entry.code,
            zh: typeof entry.zh === "string" ? entry.zh : null,
            en: typeof entry.en === "string" ? entry.en : null,
          }))
      : [];
    const known = new Set(base.map((entry) => entry.code));
    const extras = Array.from(
      new Set(
        (Array.isArray(selected) ? selected : [])
          .map((code) =>
            typeof code === "string" ? code.trim().toUpperCase() : ""
          )
          .filter((code) => code && !known.has(code))
      )
    )
      .sort()
      .map((code) => ({ code, zh: null, en: null }));
    return base.concat(extras);
  }

  function normalizeAirlineCodeInput(value) {
    return typeof value === "string" ? value.trim().toUpperCase() : "";
  }

  function isValidAirlineCode(value) {
    return typeof value === "string" && AIRLINE_CODE.test(value);
  }

  function isValidAirportCode(value) {
    return typeof value === "string" && AIRPORT_CODE.test(value);
  }

  function resolveAirlineName(entry) {
    if (!entry || typeof entry !== "object") return "";
    if (typeof entry.zh === "string" && entry.zh.trim()) return entry.zh.trim();
    if (typeof entry.en === "string" && entry.en.trim()) return entry.en.trim();
    return typeof entry.code === "string" ? entry.code.trim() : "";
  }

  function formatAirlineLabel(entry) {
    if (!entry || typeof entry !== "object") return "";
    const code =
      typeof entry.code === "string" ? entry.code.trim().toUpperCase() : "";
    const name = resolveAirlineName(entry);
    if (!code) return name;
    if (!name || name === code) return code;
    return `${name}（${code}）`;
  }

  function normalizeDraft(draft, airports) {
    const source = draft && typeof draft === "object" ? draft : {};
    const airlines = Array.isArray(source.airlines)
      ? Array.from(
          new Set(
            source.airlines
              .map((code) =>
                typeof code === "string" ? code.trim().toUpperCase() : ""
              )
              .filter(Boolean)
          )
        ).sort()
      : [];
    const limitAirlines =
      typeof source.limitAirlines === "boolean"
        ? source.limitAirlines
        : airlines.length > 0;
    const notifyEnabled = Boolean(source.notifyEnabled);
    const notifyTime =
      typeof source.notifyTime === "string" ? source.notifyTime.trim() : "";
    const maxStops = isValidMaxStops(source.maxStops) ? source.maxStops : "";
    const resultLimit = isValidPushResultLimit(source.resultLimit)
      ? source.resultLimit
      : DEFAULT_PUSH_RESULT_LIMIT;
    const sourceValue = normalizeSource(source.source) || DEFAULT_SOURCE;
    return {
      destination: resolveDestinationCode(source.destination, airports),
      dateStart:
        typeof source.dateStart === "string" ? source.dateStart.trim() : "",
      dateEnd:
        typeof source.dateEnd === "string" ? source.dateEnd.trim() : "",
      airlines,
      limitAirlines,
      notifyEnabled,
      notifyTime,
      maxStops,
      resultLimit,
      source: sourceValue,
    };
  }

  function draftsEqual(left, right, airports) {
    const a = normalizeDraft(left, airports);
    const b = normalizeDraft(right, airports);
    if (
      a.destination !== b.destination ||
      a.dateStart !== b.dateStart ||
      a.dateEnd !== b.dateEnd ||
      a.notifyEnabled !== b.notifyEnabled ||
      a.notifyTime !== b.notifyTime ||
      a.limitAirlines !== b.limitAirlines ||
      a.maxStops !== b.maxStops ||
      a.resultLimit !== b.resultLimit ||
      a.source !== b.source
    ) {
      return false;
    }
    if (!a.limitAirlines) return true;
    if (a.airlines.length !== b.airlines.length) {
      return false;
    }
    return a.airlines.every((code, index) => code === b.airlines[index]);
  }

  function isValidNotifyTime(value) {
    return typeof value === "string" && NOTIFY_TIME.test(value);
  }

  function formatDuration(minutes) {
    const total = Number(minutes);
    if (!Number.isFinite(total) || total < 0) return "";
    const rounded = Math.trunc(total);
    const hours = Math.floor(rounded / 60);
    const rest = rounded % 60;
    if (hours && rest) return `${hours} 小時 ${rest} 分`;
    if (hours) return `${hours} 小時`;
    return `${rest} 分`;
  }

  function formatFlightTime(value) {
    if (typeof value !== "string") return "";
    const text = value.trim();
    if (!text) return "";
    // Matches the API's isoformat (HH:MM:SS) and already-short HH:MM,
    // mirroring the bot messages' strftime("%H:%M") 24-hour display.
    const match = /^([01][0-9]|2[0-3]):([0-5][0-9])(?::[0-5][0-9](?:\.\d+)?)?$/.exec(
      text
    );
    return match ? `${match[1]}:${match[2]}` : text;
  }

  function formatReturnLine(offer) {
    if (!offer || typeof offer !== "object") return "";
    const date =
      offer.return_date === null || offer.return_date === undefined
        ? ""
        : String(offer.return_date);
    const base = "回程 " + date;
    const departure = formatFlightTime(offer.return_departure_time);
    const arrival = formatFlightTime(offer.return_arrival_time);
    const departureValid =
      typeof offer.return_departure_time === "string" &&
      /^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(departure);
    const arrivalValid =
      typeof offer.return_arrival_time === "string" &&
      /^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(arrival);
    const minutes = offer.return_duration_minutes;
    if (
      !departureValid ||
      !arrivalValid ||
      typeof minutes !== "number" ||
      !Number.isFinite(minutes) ||
      minutes < 0
    ) {
      return base;
    }
    const duration = formatDuration(minutes);
    if (!duration) return base;
    return base + "｜" + departure + "–" + arrival + "（" + duration + "）";
  }

  function formatPriceTwd(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "";
    const rounded = Math.trunc(number);
    const sign = rounded < 0 ? "-" : "";
    const digits = String(Math.abs(rounded)).replace(
      /\B(?=(\d{3})+(?!\d))/g,
      ","
    );
    return `NT$${sign}${digits}`;
  }

  function safeHttpUrl(value) {
    if (typeof value !== "string" || !value.trim()) return null;
    try {
      const parsed = new URL(value.trim());
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
    } catch (error) {
      return null;
    }
    return null;
  }

  function offerAirlineLabel(offer, catalog) {
    if (!offer || typeof offer !== "object") return "";
    const code =
      typeof offer.airline_code === "string"
        ? offer.airline_code.trim()
        : "";
    let name =
      typeof offer.airline === "string" ? offer.airline.trim() : "";
    if (!name && Array.isArray(catalog) && code) {
      const hit = catalog.find((entry) => entry && entry.code === code);
      if (hit) name = resolveAirlineName(hit);
    }
    if (name && code) return `${name}（${code}）`;
    return name || code;
  }

  function airlineTagParts(value) {
    const text = typeof value === "string" ? value.trim() : "";
    if (!text) return null;
    const index = text.indexOf(AIRLINE_TAG_SEPARATOR);
    if (index === -1) return { prefix: text, detail: "" };
    return {
      prefix: text.slice(0, index),
      detail: text.slice(index),
    };
  }

  return {
    parseIsoDate,
    formatIsoDate,
    adjustReturnDate,
    filterAirports,
    formatAirportLabel,
    airportLabelForCode,
    resolveDestinationCode,
    filterAirlines,
    airlineEntries,
    normalizeAirlineCodeInput,
    isValidAirlineCode,
    isValidAirportCode,
    resolveAirlineName,
    formatAirlineLabel,
    normalizeDraft,
    draftsEqual,
    isValidNotifyTime,
    formatDuration,
    formatFlightTime,
    formatReturnLine,
    formatPriceTwd,
    safeHttpUrl,
    offerAirlineLabel,
    airlineTagParts,
    MAX_RESULT_OFFERS,
    transferTagText,
    isValidMaxStops,
    PUSH_RESULT_LIMIT_VALUES,
    DEFAULT_PUSH_RESULT_LIMIT,
    isValidPushResultLimit,
    SOURCES,
    DEFAULT_SOURCE,
    DEFAULT_SOURCE_LABEL,
    OFFER_SOURCE_FALLBACK_LABEL,
    normalizeSource,
    isValidSource,
    offerSourceLabel,
    CODESHARE_COMPACT_TAG_TEXT,
  };
});
