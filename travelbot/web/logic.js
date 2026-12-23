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
  const RETURN_MAX_OFFSET_DAYS = 30;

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

  function addDays(isoDate, days) {
    const ms = parseIsoDate(isoDate);
    if (ms === null || !Number.isInteger(days)) return null;
    return formatIsoDate(ms + days * 86400000);
  }

  function buildDateOptions(startIso, endIso) {
    const start = parseIsoDate(startIso);
    const end = parseIsoDate(endIso);
    if (start === null || end === null || start > end) return [];
    const options = [];
    for (let cursor = start; cursor <= end; cursor += 86400000) {
      options.push(formatIsoDate(cursor));
      if (options.length > 10000) break;
    }
    return options;
  }

  function adjustReturnDate(startIso, previousEndIso) {
    const start = parseIsoDate(startIso);
    if (start === null) return null;
    const previousEnd = parseIsoDate(previousEndIso);
    if (previousEnd === null) return startIso;
    const maxEnd = parseIsoDate(
      addDays(startIso, RETURN_MAX_OFFSET_DAYS)
    );
    if (previousEnd < start) return startIso;
    if (previousEnd > maxEnd) {
      return addDays(startIso, RETURN_MAX_OFFSET_DAYS);
    }
    return previousEndIso;
  }

  function filterAirports(airports, query) {
    if (!Array.isArray(airports)) return [];
    const raw = typeof query === "string" ? query.trim().toLowerCase() : "";
    if (!raw) return airports.slice();
    const terms = raw.split(/\s+/).filter(Boolean);
    return airports.filter((airport) => {
      if (!airport || typeof airport !== "object") return false;
      const haystack = [airport.code, airport.zh, airport.en]
        .filter((part) => typeof part === "string")
        .join(" ")
        .toLowerCase();
      return terms.every((term) => haystack.includes(term));
    });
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

  return {
    RETURN_MAX_OFFSET_DAYS,
    parseIsoDate,
    formatIsoDate,
    addDays,
    buildDateOptions,
    adjustReturnDate,
    filterAirports,
    resolveAirlineName,
    formatAirlineLabel,
    isValidNotifyTime,
    formatDuration,
    formatPriceTwd,
    safeHttpUrl,
    offerAirlineLabel,
  };
});
