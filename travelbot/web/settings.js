(function () {
  "use strict";

  const Logic = window.TravelBotLogic;
  const STORAGE_KEY = "travelbot.lineWeb.longToken";
  const AUTH_EXPIRED_MESSAGE =
    "連結已失效或已使用，請回到聊天室：LINE 點選底部選單的「設定」，Telegram 傳送 /start 取得新的「開啟設定」按鈕。";
  const AUTH_MISSING_MESSAGE =
    "請從聊天室開啟此頁：LINE 點選底部選單的「設定」，Telegram 傳送 /start 取得「開啟設定」按鈕。";
  const AUTH_RETRY_MESSAGE =
    "目前無法連線至伺服器，請稍後重新整理此頁再試。";
  const TOAST_SUCCESS_MS = 3500;
  const TOAST_ERROR_MS = 5000;

  let memoryToken = null;
  let activeToken = null;
  let state = null;
  let queryInFlight = false;
  let applyInFlight = false;
  let revertInFlight = false;
  let draftAirlines = [];
  let draftLimitAirlines = false;
  let airlineSearchQuery = "";
  const toastTimers = { success: null, error: null };

  const elements = {};

  function byId(id) {
    return document.getElementById(id);
  }

  function cacheElements() {
    [
      "bootStatus",
      "app",
      "authError",
      "authErrorMessage",
      "toastSuccess",
      "toastError",
      "routeSummary",
      "settingsForm",
      "source",
      "destinationCombo",
      "destinationInput",
      "destinationClearButton",
      "destinationList",
      "startDate",
      "endDate",
      "maxStops",
      "limitAirlinesCheckbox",
      "airlineFilterSection",
      "airlineSelection",
      "airlineCombo",
      "airlineDropdownButton",
      "airlinePanel",
      "airlineSearchInput",
      "airlineList",
      "addAirlineInput",
      "addAirlineButton",
      "notifyEnabled",
      "notifyTime",
      "resultLimit",
      "applySettingsButton",
      "revertSettingsButton",
      "queryButton",
      "queryStatus",
      "resultsList",
    ].forEach(function (id) {
      elements[id] = byId(id);
    });
  }

  function readStoredToken() {
    try {
      const stored = window.localStorage.getItem(STORAGE_KEY);
      if (stored) return stored;
    } catch (error) {
      /* storage unavailable: use memory fallback */
    }
    return memoryToken;
  }

  function storeToken(token) {
    memoryToken = token;
    try {
      window.localStorage.setItem(STORAGE_KEY, token);
    } catch (error) {
      /* memory fallback already set */
    }
  }

  function clearStoredToken() {
    memoryToken = null;
    try {
      window.localStorage.removeItem(STORAGE_KEY);
    } catch (error) {
      /* ignore storage failure */
    }
  }

  function readHashToken() {
    const raw = window.location.hash.startsWith("#")
      ? window.location.hash.slice(1)
      : window.location.hash;
    if (!raw) return "";
    try {
      return new URLSearchParams(raw).get("token") || "";
    } catch (error) {
      return "";
    }
  }

  function clearHash() {
    try {
      window.history.replaceState(
        null,
        "",
        window.location.pathname + window.location.search
      );
    } catch (error) {
      /* ignore history failures */
    }
  }

  async function requestJson(path, options) {
    const settings = options || {};
    const headers = { "ngrok-skip-browser-warning": "1" };
    if (settings.token) headers.Authorization = "Bearer " + settings.token;
    if (settings.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    let response;
    try {
      response = await fetch(path, {
        method: settings.method || "GET",
        headers: headers,
        body:
          settings.body !== undefined
            ? JSON.stringify(settings.body)
            : undefined,
        cache: "no-store",
      });
    } catch (error) {
      return { ok: false, status: 0, data: null, networkError: true };
    }
    let data = null;
    try {
      data = await response.json();
    } catch (error) {
      data = null;
    }
    return { ok: response.ok, status: response.status, data: data };
  }

  function showAuthError(message) {
    elements.authErrorMessage.textContent = message;
    elements.authError.hidden = false;
    elements.app.hidden = true;
    elements.bootStatus.hidden = true;
  }

  function hideAuthError() {
    elements.authError.hidden = true;
    elements.authErrorMessage.textContent = "";
    elements.app.hidden = false;
    elements.bootStatus.hidden = true;
  }

  function showToast(kind, message) {
    const element =
      kind === "error" ? elements.toastError : elements.toastSuccess;
    if (!element) return;
    element.textContent = message;
    element.classList.add("is-visible");
    if (toastTimers[kind] !== null) {
      window.clearTimeout(toastTimers[kind]);
    }
    toastTimers[kind] = window.setTimeout(
      function () {
        element.classList.remove("is-visible");
        element.textContent = "";
        toastTimers[kind] = null;
      },
      kind === "error" ? TOAST_ERROR_MS : TOAST_SUCCESS_MS
    );
  }

  function errorMessage(data, fallback) {
    if (data && typeof data.message === "string" && data.message.trim()) {
      return data.message;
    }
    if (data && data.error === "unauthorized") {
      return AUTH_EXPIRED_MESSAGE;
    }
    return fallback || "操作失敗，請稍後再試。";
  }

  async function callApi(path, options) {
    const result = await requestJson(path, Object.assign({}, options, {
      token: activeToken,
    }));
    if (result.status === 401) {
      clearStoredToken();
      activeToken = null;
      showAuthError(AUTH_EXPIRED_MESSAGE);
      return { authFailed: true };
    }
    return result;
  }

  function normalizeSettings(data) {
    const bounds = data && data.date_bounds ? data.date_bounds : {};
    const notify = data && data.notify ? data.notify : {};
    const enabled = notify.enabled === true;
    const limitedAirlines = Array.isArray(data.airlines)
      ? data.airlines.map(String)
      : null;
    const maxStops =
      data.max_stops === 0 || data.max_stops === 1 || data.max_stops === 2
        ? String(data.max_stops)
        : "";
    const hasTopLevelResultLimit = Boolean(
      data &&
        Object.prototype.hasOwnProperty.call(data, "result_limit")
    );
    const rawResultLimitSource = hasTopLevelResultLimit
      ? data.result_limit
      : notify.result_limit;
    const rawResultLimit =
      typeof rawResultLimitSource === "number" &&
      Number.isInteger(rawResultLimitSource)
        ? String(rawResultLimitSource)
        : "";
    const resultLimit = Logic.isValidPushResultLimit(rawResultLimit)
      ? rawResultLimit
      : Logic.DEFAULT_PUSH_RESULT_LIMIT;
    const sourceValue = Logic.normalizeSource(data.source) || Logic.DEFAULT_SOURCE;
    return {
      origin: String(data.origin || ""),
      destination: String(data.destination || ""),
      dateStart: String(data.date_start || ""),
      dateEnd: String(data.date_end || ""),
      airlines: limitedAirlines,
      limitAirlines: limitedAirlines !== null,
      maxStops: maxStops,
      source: sourceValue,
      notifyEnabled: enabled,
      notifyTime:
        enabled && typeof notify.time === "string" ? notify.time : "",
      resultLimit: resultLimit,
      today: String(data.today || ""),
      startMin: String(bounds.start_min || data.today || ""),
      airports: Array.isArray(data.airports) ? data.airports : [],
      airlineCatalog: Array.isArray(data.airlines_catalog)
        ? data.airlines_catalog
        : [],
    };
  }

  function applySettings(data) {
    state = normalizeSettings(data);
    draftAirlines = (state.airlines || []).slice().sort();
    draftLimitAirlines = state.limitAirlines;
    airlineSearchQuery = "";
    elements.airlineSearchInput.value = "";
    hideDestinationOptions();
    hideAirlineOptions();
    renderAll();
  }

  function renderAll() {
    const destinationLabel = Logic.airportLabelForCode(
      state.airports,
      state.destination
    );
    elements.routeSummary.textContent =
      "目前航線：" + state.origin + " ⇄ " + destinationLabel;
    elements.destinationInput.value = destinationLabel;
    syncDestinationClearButton();
    renderDates();
    renderMaxStops();
    renderSource();
    renderResultLimit();
    renderAirlineFilter();
    renderNotify();
  }

  function renderMaxStops() {
    elements.maxStops.value = state.maxStops;
  }

  function renderSource() {
    elements.source.value = state.source || Logic.DEFAULT_SOURCE;
  }

  function renderResultLimit() {
    elements.resultLimit.value =
      state.resultLimit || Logic.DEFAULT_PUSH_RESULT_LIMIT;
  }

  function renderAirlineFilter() {
    elements.limitAirlinesCheckbox.checked = draftLimitAirlines;
    elements.airlineFilterSection.hidden = !draftLimitAirlines;
    if (!draftLimitAirlines) {
      hideAirlineOptions();
    }
    renderAirlineSelection();
  }

  function renderDates() {
    elements.startDate.value = state.dateStart;
    elements.endDate.value = state.dateEnd;
    syncDateConstraints();
  }

  function syncDateConstraints() {
    const startMin = state.startMin || state.today || "";
    elements.startDate.min = startMin;
    const endMin = elements.startDate.value || startMin;
    elements.endDate.min = endMin;
  }

  function onStartDateChange() {
    const adjusted = Logic.adjustReturnDate(
      elements.startDate.value,
      elements.endDate.value
    );
    if (adjusted !== elements.endDate.value) {
      elements.endDate.value = adjusted;
    }
    syncDateConstraints();
  }

  function renderNotify() {
    elements.notifyEnabled.checked = state.notifyEnabled;
    elements.notifyTime.value = state.notifyTime || "";
  }

  function hideDestinationOptions() {
    elements.destinationList.hidden = true;
    elements.destinationList.replaceChildren();
    elements.destinationInput.setAttribute("aria-expanded", "false");
  }

  function syncDestinationClearButton() {
    elements.destinationClearButton.hidden =
      elements.destinationInput.value.length === 0;
  }

  function clearDestinationInput() {
    elements.destinationInput.value = "";
    syncDestinationClearButton();
    renderDestinationOptions("");
  }

  function renderDestinationOptions(query) {
    const matches = Logic.filterAirports(state.airports, query);
    elements.destinationList.replaceChildren();
    if (!matches.length) {
      const empty = document.createElement("li");
      empty.className = "hint";
      empty.textContent = "找不到符合的機場，仍可直接輸入 3 碼 IATA。";
      elements.destinationList.appendChild(empty);
    } else {
      matches.forEach(function (airport) {
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.className = "option-button";
        button.setAttribute("role", "option");
        button.setAttribute("aria-selected", "false");
        button.textContent = Logic.formatAirportLabel(airport);
        button.addEventListener("click", function () {
          elements.destinationInput.value = Logic.formatAirportLabel(airport);
          syncDestinationClearButton();
          hideDestinationOptions();
        });
        item.appendChild(button);
        elements.destinationList.appendChild(item);
      });
    }
    elements.destinationList.hidden = false;
    elements.destinationInput.setAttribute("aria-expanded", "true");
  }

  function selectableAirlineEntries() {
    return Logic.airlineEntries(
      state.airlineCatalog,
      (state.airlines || []).concat(draftAirlines)
    );
  }

  function renderAirlineSelection() {
    elements.airlineSelection.replaceChildren();
    if (!draftAirlines.length) {
      const empty = document.createElement("p");
      empty.className = "hint";
      empty.textContent = "尚未選擇航空公司（至少需保留 1 家）。";
      elements.airlineSelection.appendChild(empty);
      return;
    }
    const entries = selectableAirlineEntries();
    const byCode = {};
    entries.forEach(function (entry) {
      byCode[entry.code] = entry;
    });
    draftAirlines.forEach(function (code) {
      const chip = document.createElement("span");
      chip.className = "airline-chip";
      chip.textContent = Logic.formatAirlineLabel(
        byCode[code] || { code: code, zh: null, en: null }
      );
      elements.airlineSelection.appendChild(chip);
    });
  }

  function hideAirlineOptions() {
    elements.airlinePanel.hidden = true;
    elements.airlineList.hidden = true;
    elements.airlineList.replaceChildren();
    elements.airlineSearchInput.setAttribute("aria-expanded", "false");
    elements.airlineDropdownButton.setAttribute("aria-expanded", "false");
  }

  function renderAirlineList() {
    const entries = Logic.filterAirlines(
      selectableAirlineEntries(),
      airlineSearchQuery
    );
    elements.airlineList.replaceChildren();
    if (!entries.length) {
      const empty = document.createElement("li");
      empty.className = "hint";
      empty.textContent = "找不到符合的航空公司，可於下方新增 2 碼代碼。";
      elements.airlineList.appendChild(empty);
    } else {
      entries.forEach(function (entry) {
        const selected = draftAirlines.indexOf(entry.code) !== -1;
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.className =
          "option-button" + (selected ? " option-selected" : "");
        button.setAttribute("role", "option");
        button.setAttribute("aria-selected", selected ? "true" : "false");
        button.textContent =
          (selected ? "✓ " : "") + Logic.formatAirlineLabel(entry);
        button.addEventListener("click", function (event) {
          if (event && typeof event.stopPropagation === "function") {
            event.stopPropagation();
          }
          toggleAirline(entry.code);
        });
        item.appendChild(button);
        elements.airlineList.appendChild(item);
      });
    }
    elements.airlinePanel.hidden = false;
    elements.airlineList.hidden = false;
    elements.airlineSearchInput.setAttribute("aria-expanded", "true");
    elements.airlineDropdownButton.setAttribute("aria-expanded", "true");
  }

  function toggleAirlineDropdown() {
    if (elements.airlinePanel.hidden) {
      renderAirlineList();
    } else {
      hideAirlineOptions();
    }
  }

  function toggleAirline(code) {
    const active = draftAirlines.indexOf(code) !== -1;
    if (active && draftAirlines.length <= 1) {
      showToast("error", "至少需保留 1 家航空公司。");
      return;
    }
    if (active) {
      draftAirlines = draftAirlines.filter(function (item) {
        return item !== code;
      });
    } else {
      draftAirlines = draftAirlines.concat([code]).sort();
    }
    renderAirlineSelection();
    renderAirlineList();
  }

  function addCustomAirline() {
    const code = Logic.normalizeAirlineCodeInput(elements.addAirlineInput.value);
    if (!Logic.isValidAirlineCode(code)) {
      showToast("error", "航空公司代碼需為 2 碼英數。");
      return;
    }
    if (draftAirlines.indexOf(code) !== -1) {
      showToast("error", "航空公司 " + code + " 已在清單中。");
      return;
    }
    elements.addAirlineInput.value = "";
    draftAirlines = draftAirlines.concat([code]).sort();
    renderAirlineSelection();
    if (!elements.airlineList.hidden) {
      renderAirlineList();
    }
  }

  function readDraft() {
    return {
      destination: elements.destinationInput.value,
      dateStart: elements.startDate.value,
      dateEnd: elements.endDate.value,
      airlines: draftAirlines.slice(),
      limitAirlines: draftLimitAirlines,
      notifyEnabled: elements.notifyEnabled.checked,
      notifyTime: elements.notifyTime.value,
      resultLimit: elements.resultLimit.value,
      maxStops: elements.maxStops.value,
      source: elements.source.value,
    };
  }

  function baselineDraft() {
    return {
      destination: state.destination,
      dateStart: state.dateStart,
      dateEnd: state.dateEnd,
      airlines: (state.airlines || []).slice(),
      limitAirlines: state.limitAirlines,
      notifyEnabled: state.notifyEnabled,
      notifyTime: state.notifyTime,
      resultLimit: state.resultLimit,
      maxStops: state.maxStops,
      source: state.source,
    };
  }

  function isDirty() {
    if (!state) return false;
    return !Logic.draftsEqual(readDraft(), baselineDraft(), state.airports);
  }

  function validateDraft(draft) {
    const normalized = Logic.normalizeDraft(draft, state.airports);
    if (
      draft &&
      typeof draft === "object" &&
      draft.source !== undefined &&
      !Logic.isValidSource(draft.source)
    ) {
      return "機票來源需為 Google Flights 或 Skyscanner。";
    }
    if (
      draft &&
      typeof draft === "object" &&
      draft.maxStops !== undefined &&
      !Logic.isValidMaxStops(draft.maxStops)
    ) {
      return "轉機次數上限需為不限航班、直飛、最多轉機 1 次或最多轉機 2 次。";
    }
    if (
      draft &&
      typeof draft === "object" &&
      draft.resultLimit !== undefined &&
      !Logic.isValidPushResultLimit(draft.resultLimit)
    ) {
      return "回傳筆數需為 5、10、15、20 或 25。";
    }
    if (!Logic.isValidAirportCode(normalized.destination)) {
      return "目的地需為 3 碼 IATA 機場代碼。";
    }
    if (normalized.destination === state.origin) {
      return "目的地不得與出發地相同（" + state.origin + "）。";
    }
    if (
      Logic.parseIsoDate(normalized.dateStart) === null ||
      Logic.parseIsoDate(normalized.dateEnd) === null
    ) {
      return "日期格式需為 YYYY-MM-DD。";
    }
    if (normalized.dateEnd < normalized.dateStart) {
      return "出發日不得晚於回程日。";
    }
    const today = state.startMin || state.today;
    if (today && normalized.dateStart < today) {
      return "出發日不得早於今天。";
    }
    if (normalized.limitAirlines) {
      if (!normalized.airlines.length) {
        return "航空公司清單至少需包含 1 家航空公司。";
      }
      for (let index = 0; index < normalized.airlines.length; index += 1) {
        if (!Logic.isValidAirlineCode(normalized.airlines[index])) {
          return "航空公司代碼需為 2 碼英數。";
        }
      }
    }
    if (
      normalized.notifyEnabled &&
      !Logic.isValidNotifyTime(normalized.notifyTime)
    ) {
      return "時間格式需為 HH:MM（24 小時制，00:00～23:59）。";
    }
    return "";
  }

  function setFormBusy(busy) {
    elements.applySettingsButton.disabled = busy;
    elements.revertSettingsButton.disabled = busy;
  }

  async function applyFormSettings() {
    if (!state || applyInFlight || revertInFlight) return;
    const draft = readDraft();
    const validation = validateDraft(draft);
    if (validation) {
      showToast("error", validation);
      return;
    }
    const normalized = Logic.normalizeDraft(draft, state.airports);
    const body = {
      destination: normalized.destination,
      date_start: normalized.dateStart,
      date_end: normalized.dateEnd,
      airlines: normalized.limitAirlines ? normalized.airlines : null,
      max_stops: normalized.maxStops === "" ? null : Number(normalized.maxStops),
      source: normalized.source,
      result_limit: Number(normalized.resultLimit),
      notify: normalized.notifyEnabled
        ? {
            enabled: true,
            time: normalized.notifyTime,
          }
        : { enabled: false },
    };
    applyInFlight = true;
    setFormBusy(true);
    try {
      const result = await callApi("/api/line-web/settings", {
        method: "PUT",
        body: body,
      });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showToast("error", errorMessage(result.data, "套用失敗，請稍後再試。"));
        return;
      }
      applySettings(result.data);
      showToast("success", "設定已套用。");
    } finally {
      applyInFlight = false;
      setFormBusy(false);
    }
  }

  async function revertSettings() {
    if (!state || applyInFlight || revertInFlight) return;
    revertInFlight = true;
    setFormBusy(true);
    try {
      const result = await callApi("/api/line-web/settings", { method: "GET" });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showToast(
          "error",
          errorMessage(result.data, "無法取得目前設定，請稍後再試。")
        );
        return;
      }
      applySettings(result.data);
      showToast("success", "已還原為目前儲存的設定。");
    } finally {
      revertInFlight = false;
      setFormBusy(false);
    }
  }

  function clearResults(statusText) {
    elements.resultsList.replaceChildren();
    elements.queryStatus.textContent = statusText || "";
  }

  function appendTextLine(parent, className, text) {
    const line = document.createElement("p");
    line.className = className;
    line.textContent = text;
    parent.appendChild(line);
  }

  function appendCodeshareTag(parent, value) {
    const parts = Logic.airlineTagParts(value);
    if (!parts) return;
    const tag = document.createElement("span");
    tag.className = "offer-tag offer-tag-codeshare";
    const prefix = document.createElement("span");
    prefix.className = "offer-tag-prefix";
    prefix.textContent = parts.prefix;
    tag.appendChild(prefix);
    if (parts.detail) {
      const detail = document.createElement("span");
      detail.className = "offer-tag-detail";
      detail.textContent = parts.detail;
      tag.appendChild(detail);
    }
    parent.appendChild(tag);
  }

  function renderOffers(offers) {
    elements.resultsList.replaceChildren();
    offers.slice(0, Logic.MAX_RESULT_OFFERS).forEach(function (offer) {
      const item = document.createElement("li");
      item.className = "offer-card";

      appendTextLine(
        item,
        "offer-title",
        Logic.offerAirlineLabel(offer, state.airlineCatalog) ||
          offer.airline_code ||
          "航空公司"
      );
      if (offer) {
        const transferTag = Logic.transferTagText(offer.stops);
        if (transferTag) {
          const tag = document.createElement("span");
          tag.className = "offer-tag";
          tag.textContent = transferTag;
          item.appendChild(tag);
        }
      }
      if (offer) {
        appendCodeshareTag(item, offer.airline_tag);
      }
      appendTextLine(
        item,
        "offer-line",
        String(offer.origin || "") +
          " ⇄ " +
          String(offer.destination || "")
      );
      appendTextLine(
        item,
        "offer-line",
        "去程 " +
          String(offer.departure_date || "") +
          "｜" +
          Logic.formatFlightTime(offer.departure_time) +
          "–" +
          Logic.formatFlightTime(offer.arrival_time) +
          "（" +
          Logic.formatDuration(offer.duration_minutes) +
          "）"
      );
      appendTextLine(item, "offer-line", Logic.formatReturnLine(offer));
      appendTextLine(
        item,
        "offer-price",
        Logic.formatPriceTwd(offer.total_price_twd) + " 來回總價"
      );
      const sourceLabel = Logic.offerSourceLabel(offer.source);
      appendTextLine(
        item,
        "offer-meta",
        "來源：" +
          sourceLabel +
          "｜查詢：" +
          String(offer.queried_at || "")
      );

      const safeUrl = Logic.safeHttpUrl(offer.booking_url);
      if (safeUrl) {
        const link = document.createElement("a");
        link.className = "offer-link";
        link.href = safeUrl;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "查看 " + sourceLabel;
        item.appendChild(link);
      }
      elements.resultsList.appendChild(item);
    });
  }

  async function runQuery() {
    if (queryInFlight || !state || !activeToken) return;
    if (isDirty()) {
      showToast("error", "有尚未套用的變更，請先按「套用」再查詢。");
      return;
    }
    queryInFlight = true;
    elements.queryButton.disabled = true;
    clearResults("查詢中…");
    try {
      const result = await callApi("/api/line-web/query", { method: "POST" });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        elements.queryStatus.textContent = errorMessage(
          result.data,
          "查詢暫時無法完成，請稍後再試。"
        );
        return;
      }
      const data = result.data;
      if (data.status === "results") {
        const offers = Array.isArray(data.offers) ? data.offers : [];
        renderOffers(offers);
        elements.queryStatus.textContent = "共 " + offers.length + " 筆結果";
        return;
      }
      elements.resultsList.replaceChildren();
      const fallback =
        data.status === "no_results"
          ? "查無符合條件的機票。"
          : "查詢暫時無法完成，請稍後再試。";
      elements.queryStatus.textContent =
        typeof data.message === "string" && data.message
          ? data.message
          : fallback;
    } finally {
      queryInFlight = false;
      elements.queryButton.disabled = false;
    }
  }

  function destinationFocusQuery() {
    const raw = elements.destinationInput.value;
    const trimmed = raw.trim();
    const currentCode = String(state.destination || "").toUpperCase();
    const currentLabel = Logic.airportLabelForCode(
      state.airports,
      state.destination
    );
    if (trimmed === currentLabel || trimmed.toUpperCase() === currentCode) {
      return "";
    }
    const resolvedCode = Logic.resolveDestinationCode(raw, state.airports);
    if (
      resolvedCode &&
      resolvedCode.length === 3 &&
      Array.isArray(state.airports) &&
      state.airports.some(function (airport) {
        return airport && airport.code === resolvedCode;
      })
    ) {
      return resolvedCode;
    }
    return raw;
  }

  function bindEvents() {
    elements.destinationInput.addEventListener("input", function () {
      syncDestinationClearButton();
      renderDestinationOptions(elements.destinationInput.value);
    });
    elements.destinationClearButton.addEventListener("click", function (event) {
      if (event && typeof event.preventDefault === "function") {
        event.preventDefault();
      }
      clearDestinationInput();
    });
    elements.destinationInput.addEventListener("focus", function () {
      renderDestinationOptions(destinationFocusQuery());
    });
    elements.destinationInput.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === "Escape") {
        event.preventDefault();
        hideDestinationOptions();
      }
    });

    elements.startDate.addEventListener("change", onStartDateChange);
    elements.endDate.addEventListener("change", syncDateConstraints);

    elements.limitAirlinesCheckbox.addEventListener("change", function () {
      draftLimitAirlines = elements.limitAirlinesCheckbox.checked;
      renderAirlineFilter();
    });

    elements.airlineDropdownButton.addEventListener(
      "click",
      toggleAirlineDropdown
    );
    elements.airlineDropdownButton.addEventListener(
      "keydown",
      function (event) {
        if (event.key === "Escape") {
          event.preventDefault();
          hideAirlineOptions();
        }
      }
    );
    elements.airlineSearchInput.addEventListener("input", function () {
      airlineSearchQuery = elements.airlineSearchInput.value;
      renderAirlineList();
    });
    elements.airlineSearchInput.addEventListener("focus", function () {
      if (!elements.airlinePanel.hidden) {
        renderAirlineList();
      }
    });
    elements.airlineSearchInput.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === "Escape") {
        event.preventDefault();
        hideAirlineOptions();
      }
    });
    elements.addAirlineButton.addEventListener("click", addCustomAirline);
    elements.addAirlineInput.addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        event.preventDefault();
        addCustomAirline();
      }
    });

    function isInsideAirlineControls(target) {
      return Boolean(
        (elements.airlineCombo &&
          elements.airlineCombo.contains(target)) ||
          (elements.addAirlineInput &&
            elements.addAirlineInput.contains(target)) ||
          (elements.addAirlineButton &&
            elements.addAirlineButton.contains(target))
      );
    }

    document.addEventListener("click", function (event) {
      if (
        elements.destinationCombo &&
        !elements.destinationCombo.contains(event.target)
      ) {
        hideDestinationOptions();
      }
      if (!isInsideAirlineControls(event.target)) {
        hideAirlineOptions();
      }
    });

    elements.settingsForm.addEventListener("submit", function (event) {
      event.preventDefault();
    });
    elements.applySettingsButton.addEventListener("click", applyFormSettings);
    elements.revertSettingsButton.addEventListener("click", revertSettings);
    elements.queryButton.addEventListener("click", runQuery);
  }

  async function bootstrap() {
    cacheElements();
    bindEvents();

    const hashToken = readHashToken();
    let token = "";
    if (hashToken) {
      const exchanged = await requestJson("/api/line-web/token/exchange", {
        method: "POST",
        body: { token: hashToken },
      });
      if (
        exchanged.ok &&
        exchanged.data &&
        typeof exchanged.data.token === "string"
      ) {
        clearHash();
        token = exchanged.data.token;
        storeToken(token);
      } else {
        if (exchanged.status === 400 || exchanged.status === 401) {
          clearHash();
        }
        token = readStoredToken() || "";
        if (!token) {
          showAuthError(
            exchanged.networkError || exchanged.status >= 500
              ? AUTH_RETRY_MESSAGE
              : AUTH_EXPIRED_MESSAGE
          );
          return;
        }
      }
    } else {
      token = readStoredToken() || "";
      if (!token) {
        showAuthError(AUTH_MISSING_MESSAGE);
        return;
      }
    }
    activeToken = token;

    const loaded = await requestJson("/api/line-web/settings", {
      method: "GET",
      token: activeToken,
    });
    if (loaded.status === 401) {
      clearStoredToken();
      activeToken = null;
      showAuthError(AUTH_EXPIRED_MESSAGE);
      return;
    }
    if (!loaded.ok || !loaded.data) {
      showAuthError("無法載入設定，請稍後再試。");
      return;
    }
    hideAuthError();
    applySettings(loaded.data);
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})();
