(function () {
  "use strict";

  const Logic = window.TravelBotLogic;
  const STORAGE_KEY = "travelbot.lineWeb.longToken";
  const AUTH_EXPIRED_MESSAGE =
    "連結已失效或已使用，請回到 LINE 點選最新訊息上的「設定」按鈕（桌面版可輸入 /help）。";
  const AUTH_MISSING_MESSAGE =
    "請從 LINE 訊息中的「設定」按鈕開啟此頁（桌面版可輸入 /help）。";
  const AUTH_RETRY_MESSAGE =
    "目前無法連線至伺服器，請稍後重新整理此頁再試。";

  let memoryToken = null;
  let activeToken = null;
  let state = null;
  let queryInFlight = false;
  let pendingSaves = new Set();
  let saveQueue = Promise.resolve();

  const elements = {};

  function runSave(task) {
    const next = saveQueue.then(task, task);
    saveQueue = next.then(
      function () {},
      function () {}
    );
    let tracked;
    tracked = next.then(
      function (value) {
        pendingSaves.delete(tracked);
        return value;
      },
      function () {
        pendingSaves.delete(tracked);
        showError("儲存失敗，請稍後再試。");
        return undefined;
      }
    );
    pendingSaves.add(tracked);
    return tracked;
  }

  async function waitForPendingSaves() {
    while (pendingSaves.size > 0) {
      await Promise.allSettled(Array.from(pendingSaves));
    }
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function cacheElements() {
    [
      "bootStatus",
      "app",
      "authError",
      "authErrorMessage",
      "routeSummary",
      "errorBanner",
      "statusBanner",
      "destinationCombo",
      "destinationInput",
      "destinationApply",
      "destinationList",
      "startDate",
      "endDate",
      "airlineList",
      "addAirlineInput",
      "addAirlineButton",
      "resetAirlinesButton",
      "resetSettingsButton",
      "notifyEnabled",
      "notifyTime",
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

  function showError(message) {
    elements.errorBanner.textContent = message;
    elements.errorBanner.hidden = false;
  }

  function clearError() {
    elements.errorBanner.textContent = "";
    elements.errorBanner.hidden = true;
  }

  function showStatus(message) {
    elements.statusBanner.textContent = message || "";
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
    return {
      origin: String(data.origin || ""),
      destination: String(data.destination || ""),
      dateStart: String(data.date_start || ""),
      dateEnd: String(data.date_end || ""),
      airlines: Array.isArray(data.airlines)
        ? data.airlines.map(String)
        : [],
      notifyEnabled: Boolean(
        data.notify && data.notify.enabled === true
      ),
      notifyTime:
        data.notify && typeof data.notify.time === "string"
          ? data.notify.time
          : "",
      today: String(data.today || ""),
      startMin: String(bounds.start_min || data.today || ""),
      startMax: String(bounds.start_max || ""),
      returnMaxOffsetDays: Number.isInteger(bounds.return_max_offset_days)
        ? bounds.return_max_offset_days
        : Logic.RETURN_MAX_OFFSET_DAYS,
      airports: Array.isArray(data.airports) ? data.airports : [],
      airlineCatalog: Array.isArray(data.airlines_catalog)
        ? data.airlines_catalog
        : [],
    };
  }

  function applySettings(data) {
    state = normalizeSettings(data);
    renderAll();
  }

  async function reloadSettings() {
    const result = await callApi("/api/line-web/settings", { method: "GET" });
    if (result.authFailed) return false;
    if (!result.ok || !result.data) {
      showError(errorMessage(result.data, "無法載入設定，請稍後再試。"));
      return false;
    }
    applySettings(result.data);
    return true;
  }

  function renderAll() {
    elements.routeSummary.textContent =
      "目前航線：" + state.origin + " ⇄ " + state.destination;
    elements.destinationInput.value = state.destination;
    renderDates();
    renderAirlines();
    renderNotify();
  }

  function computeDateOptions(minIso, maxIso, selectedIso) {
    const options = Logic.buildDateOptions(minIso, maxIso);
    if (
      selectedIso &&
      options.indexOf(selectedIso) === -1 &&
      Logic.parseIsoDate(selectedIso) !== null
    ) {
      options.push(selectedIso);
      options.sort();
    }
    return options;
  }

  function fillSelect(select, options, selected) {
    select.replaceChildren();
    options.forEach(function (isoDate) {
      const option = document.createElement("option");
      option.value = isoDate;
      option.textContent = isoDate;
      select.appendChild(option);
    });
    if (options.indexOf(selected) !== -1) {
      select.value = selected;
    }
  }

  function renderDates() {
    const startMax = state.startMax || Logic.addDays(state.startMin, 180);
    const startOptions = computeDateOptions(
      state.startMin,
      startMax,
      state.dateStart
    );
    fillSelect(elements.startDate, startOptions, state.dateStart);
    renderReturnOptions();
  }

  function renderReturnOptions() {
    const start = elements.startDate.value || state.dateStart;
    const maxEnd = Logic.addDays(start, state.returnMaxOffsetDays);
    const options = computeDateOptions(start, maxEnd, state.dateEnd);
    fillSelect(elements.endDate, options, state.dateEnd);
  }

  async function saveDates(startIso, endIso) {
    return runSave(async function () {
      const result = await callApi("/api/line-web/settings/dates", {
        method: "PUT",
        body: { date_start: startIso, date_end: endIso },
      });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showError(errorMessage(result.data, "日期設定失敗，請稍後再試。"));
        await reloadSettings();
        return;
      }
      clearError();
      applySettings(result.data);
      showStatus("日期已儲存。");
    });
  }

  async function saveDestination(rawValue) {
    const code = String(rawValue || "").trim().toUpperCase();
    if (!/^[A-Z]{3}$/.test(code)) {
      showError("目的地需為 3 碼 IATA 機場代碼。");
      elements.destinationInput.value = state.destination;
      return;
    }
    if (code === state.origin) {
      showError("目的地不得與出發地相同（" + state.origin + "）。");
      elements.destinationInput.value = state.destination;
      return;
    }
    return runSave(async function () {
      const result = await callApi("/api/line-web/settings/destination", {
        method: "PUT",
        body: { destination: code },
      });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showError(errorMessage(result.data, "目的地設定失敗，請稍後再試。"));
        await reloadSettings();
        return;
      }
      clearError();
      hideDestinationOptions();
      applySettings(result.data);
      showStatus("目的地已儲存。");
    });
  }

  function hideDestinationOptions() {
    elements.destinationList.hidden = true;
    elements.destinationList.replaceChildren();
    elements.destinationInput.setAttribute("aria-expanded", "false");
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
        button.textContent =
          airport.code +
          " — " +
          (airport.zh || airport.en || "") +
          (airport.en && airport.en !== airport.zh ? "（" + airport.en + "）" : "");
        button.addEventListener("click", function () {
          elements.destinationInput.value = airport.code;
          saveDestination(airport.code);
        });
        item.appendChild(button);
        elements.destinationList.appendChild(item);
      });
    }
    elements.destinationList.hidden = false;
    elements.destinationInput.setAttribute("aria-expanded", "true");
  }

  function selectableAirlineEntries() {
    const catalog = state.airlineCatalog.slice();
    const known = new Set(catalog.map(function (entry) { return entry.code; }));
    const extra = state.airlines
      .filter(function (code) { return !known.has(code); })
      .sort()
      .map(function (code) { return { code: code, zh: null, en: null }; });
    return catalog.concat(extra);
  }

  function renderAirlines() {
    const active = new Set(state.airlines);
    elements.airlineList.replaceChildren();
    selectableAirlineEntries().forEach(function (entry) {
      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.value = entry.code;
      checkbox.checked = active.has(entry.code);
      checkbox.addEventListener("change", function () {
        saveAirlinesFromCheckboxes();
      });
      const text = document.createElement("span");
      text.textContent = Logic.formatAirlineLabel(entry);
      label.appendChild(checkbox);
      label.appendChild(text);
      elements.airlineList.appendChild(label);
    });
  }

  async function saveAirlines(codes) {
    const unique = Array.from(new Set(codes));
    if (!unique.length) {
      showError("航空公司清單至少需包含 1 家航空公司。");
      renderAirlines();
      return;
    }
    return runSave(async function () {
      const result = await callApi("/api/line-web/settings/airlines", {
        method: "PUT",
        body: { airlines: unique },
      });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showError(errorMessage(result.data, "航空公司設定失敗，請稍後再試。"));
        await reloadSettings();
        return;
      }
      clearError();
      applySettings(result.data);
      showStatus("航空公司清單已儲存。");
    });
  }

  function saveAirlinesFromCheckboxes() {
    const codes = Array.from(
      elements.airlineList.querySelectorAll("input[type=checkbox]:checked")
    ).map(function (input) { return input.value; });
    saveAirlines(codes);
  }

  async function resetAirlines() {
    return runSave(async function () {
      const result = await callApi("/api/line-web/settings/airlines/reset", {
        method: "POST",
      });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showError(errorMessage(result.data, "航空公司重設失敗，請稍後再試。"));
        await reloadSettings();
        return;
      }
      clearError();
      applySettings(result.data);
      showStatus("航空公司清單已重設為預設。");
    });
  }

  function renderNotify() {
    elements.notifyEnabled.checked = state.notifyEnabled;
    elements.notifyTime.value = state.notifyTime || "";
  }

  async function saveNotify(enabled, time) {
    const body = enabled ? { enabled: true, time: time } : { enabled: false };
    return runSave(async function () {
      const result = await callApi("/api/line-web/notify", {
        method: "PUT",
        body: body,
      });
      if (result.authFailed) return;
      if (!result.ok || !result.data) {
        showError(errorMessage(result.data, "推播設定失敗，請稍後再試。"));
        await reloadSettings();
        return;
      }
      clearError();
      applySettings(result.data);
      showStatus(enabled ? "每日推播已開啟。" : "每日推播已關閉。");
    });
  }

  async function onNotifyToggle() {
    if (elements.notifyEnabled.checked) {
      const time = elements.notifyTime.value.trim();
      if (!Logic.isValidNotifyTime(time)) {
        elements.notifyEnabled.checked = false;
        showError("時間格式需為 HH:MM（24 小時制，00:00～23:59）。");
        elements.notifyTime.focus();
        return;
      }
      await saveNotify(true, time);
    } else {
      await saveNotify(false, "");
    }
  }

  async function onNotifyTimeChange() {
    const time = elements.notifyTime.value.trim();
    if (!elements.notifyEnabled.checked) {
      return;
    }
    if (!Logic.isValidNotifyTime(time)) {
      showError("時間格式需為 HH:MM（24 小時制，00:00～23:59）。");
      elements.notifyTime.value = state.notifyTime || "";
      return;
    }
    if (time !== state.notifyTime) {
      await saveNotify(true, time);
    }
  }

  async function resetSettings() {
    elements.resetSettingsButton.disabled = true;
    return runSave(async function () {
      try {
        const result = await callApi("/api/line-web/reset", { method: "POST" });
        if (result.authFailed) return;
        if (!result.ok || !result.data) {
          showError(errorMessage(result.data, "重設失敗，請稍後再試。"));
          await reloadSettings();
          return;
        }
        clearError();
        applySettings(result.data);
        clearResults("");
        showStatus("已重設個人設定。");
      } finally {
        elements.resetSettingsButton.disabled = false;
      }
    });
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

  function renderOffers(offers) {
    elements.resultsList.replaceChildren();
    offers.slice(0, 20).forEach(function (offer) {
      const item = document.createElement("li");
      item.className = "offer-card";

      appendTextLine(
        item,
        "offer-title",
        Logic.offerAirlineLabel(offer, state.airlineCatalog) ||
          offer.airline_code ||
          "航空公司"
      );
      appendTextLine(
        item,
        "offer-line",
        String(offer.origin || "") +
          " ⇄ " +
          String(offer.destination || "") +
          "｜去程 " +
          String(offer.departure_date || "") +
          "｜回程 " +
          String(offer.return_date || "")
      );
      appendTextLine(
        item,
        "offer-line",
        String(offer.departure_time || "") +
          "–" +
          String(offer.arrival_time || "") +
          "（" +
          Logic.formatDuration(offer.duration_minutes) +
          "）"
      );
      appendTextLine(
        item,
        "offer-price",
        Logic.formatPriceTwd(offer.total_price_twd) + " 來回總價"
      );
      appendTextLine(
        item,
        "offer-meta",
        "來源：" +
          String(offer.source || "") +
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
        link.textContent = "查看 Google Flights";
        item.appendChild(link);
      }
      elements.resultsList.appendChild(item);
    });
  }

  async function runQuery() {
    if (queryInFlight) return;
    queryInFlight = true;
    elements.queryButton.disabled = true;
    clearResults("查詢中…");
    await waitForPendingSaves();
    if (!activeToken) {
      queryInFlight = false;
      elements.queryButton.disabled = false;
      return;
    }
    const result = await callApi("/api/line-web/query", { method: "POST" });
    queryInFlight = false;
    elements.queryButton.disabled = false;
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
      elements.queryStatus.textContent =
        "共 " + offers.length + " 筆結果";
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
  }

  function bindEvents() {
    elements.destinationInput.addEventListener("input", function () {
      renderDestinationOptions(elements.destinationInput.value);
    });
    elements.destinationInput.addEventListener("focus", function () {
      const current = elements.destinationInput.value.trim().toUpperCase();
      renderDestinationOptions(
        current === (state.destination || "") ? "" : elements.destinationInput.value
      );
    });
    elements.destinationInput.addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        event.preventDefault();
        hideDestinationOptions();
        saveDestination(elements.destinationInput.value);
      } else if (event.key === "Escape") {
        hideDestinationOptions();
      }
    });
    elements.destinationApply.addEventListener("click", function () {
      hideDestinationOptions();
      saveDestination(elements.destinationInput.value);
    });
    document.addEventListener("click", function (event) {
      if (!elements.destinationCombo.contains(event.target)) {
        hideDestinationOptions();
      }
    });

    elements.startDate.addEventListener("change", function () {
      const newStart = elements.startDate.value;
      const adjustedEnd = Logic.adjustReturnDate(
        newStart,
        elements.endDate.value
      );
      saveDates(newStart, adjustedEnd);
    });
    elements.endDate.addEventListener("change", function () {
      saveDates(elements.startDate.value, elements.endDate.value);
    });

    elements.addAirlineButton.addEventListener("click", function () {
      const code = elements.addAirlineInput.value.trim().toUpperCase();
      if (!/^[A-Z0-9]{2}$/.test(code)) {
        showError("航空公司代碼需為 2 碼英數。");
        return;
      }
      if (state.airlines.indexOf(code) !== -1) {
        showError("航空公司 " + code + " 已在清單中。");
        return;
      }
      elements.addAirlineInput.value = "";
      saveAirlines(state.airlines.concat([code]));
    });
    elements.addAirlineInput.addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        event.preventDefault();
        elements.addAirlineButton.click();
      }
    });
    elements.resetAirlinesButton.addEventListener("click", resetAirlines);
    elements.resetSettingsButton.addEventListener("click", resetSettings);

    elements.notifyEnabled.addEventListener("change", onNotifyToggle);
    elements.notifyTime.addEventListener("change", onNotifyTimeChange);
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
