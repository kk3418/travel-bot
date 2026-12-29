from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_JS = ROOT / "travelbot" / "web" / "settings.js"
LOGIC_JS = ROOT / "travelbot" / "web" / "logic.js"

HARNESS = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const logicCode = fs.readFileSync(process.argv[2], "utf8");

let focusCalls = 0;

function makeElement(tag) {
  const el = {
    id: "",
    tagName: String(tag || "").toUpperCase(),
    value: "",
    checked: false,
    hidden: false,
    disabled: false,
    textContent: "",
    className: "",
    type: "",
    href: "",
    rel: "",
    target: "",
    min: "",
    max: "",
    children: [],
    parent: null,
    ownerDocument: null,
    listeners: {},
    attrs: {},
    _classes: new Set(),
    classList: {
      add(name) { el._classes.add(name); },
      remove(name) { el._classes.delete(name); },
      contains(name) { return el._classes.has(name); },
    },
    addEventListener(type, fn) {
      (this.listeners[type] ||= []).push(fn);
    },
    setAttribute(key, value) { this.attrs[key] = String(value); },
    getAttribute(key) {
      return Object.prototype.hasOwnProperty.call(this.attrs, key)
        ? this.attrs[key]
        : null;
    },
    appendChild(child) {
      child.parent = this;
      this.children.push(child);
      return child;
    },
    replaceChildren() {
      this.children.forEach((child) => { child.parent = null; });
      this.children = [];
    },
    contains(node) {
      if (node === this) return true;
      return this.children.some((child) => child.contains(node));
    },
    focus() { focusCalls += 1; },
    click() {
      const event = {
        preventDefault() {},
        stopPropagation() { this._stopped = true; },
        target: this,
        currentTarget: this,
      };
      let node = this;
      while (node) {
        event.currentTarget = node;
        (node.listeners.click || []).forEach((fn) => fn(event));
        if (event._stopped) return;
        node = node.parent;
      }
      if (this.ownerDocument && this.ownerDocument._dispatchClick) {
        this.ownerDocument._dispatchClick(event);
      }
    },
  };
  return el;
}

function settingsData(overrides) {
  return Object.assign({
    origin: "TPE",
    destination: "FUK",
    date_start: "2026-12-24",
    date_end: "2026-12-31",
    airlines: ["BR", "CI", "CX", "IT", "JL", "JX"],
    max_stops: null,
    source: "skyscanner",
    result_limit: 5,
    notify: { enabled: false, time: null },
    today: "2026-12-23",
    date_bounds: { start_min: "2026-12-23" },
    airports: [
      { code: "FUK", zh: "福岡機場", en: "Fukuoka Airport", country: "日本" },
      { code: "FRA", zh: "法蘭克福機場", en: "Frankfurt Airport", country: "德國" },
      { code: "KIX", zh: "關西國際機場", en: "Kansai International Airport", country: "日本" },
    ],
    airlines_catalog: [
      { code: "CI", zh: "中華航空", en: "China Airlines" },
      { code: "BR", zh: "長榮航空", en: "EVA Air" },
      { code: "JL", zh: "日本航空", en: "Japan Airlines" },
      { code: "U2", zh: null, en: "easyJet" },
      { code: "DL", zh: "達美航空", en: "Delta Air Lines" },
      { code: "DE", zh: "神鷹航空", en: "Condor" },
      { code: "LS", zh: null, en: "Jet2.com" },
    ],
  }, overrides || {});
}

function flush(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms || 0));
}

function fireEvent(el, type, extra) {
  (el.listeners[type] || []).forEach((fn) => fn(Object.assign({
    preventDefault() {},
    target: el,
    currentTarget: el,
  }, extra || {})));
}

function walk(node, visit) {
  visit(node);
  node.children.forEach((child) => walk(child, visit));
}

function buttons(root) {
  const result = [];
  walk(root, (node) => {
    if (node.tagName === "BUTTON") result.push(node);
  });
  return result;
}

function findButton(root, text) {
  return buttons(root).find((button) => button.textContent.includes(text));
}

function makeEnv(fetchImpl, options) {
  const opts = options || {};
  const ids = [
    "bootStatus", "app", "authError", "authErrorMessage", "toastSuccess",
    "toastError", "routeSummary", "settingsForm", "destinationCombo",
    "destinationInput", "destinationClearButton", "destinationList",
    "startDate", "endDate", "maxStops", "source",
    "limitAirlinesCheckbox", "airlineFilterSection",
    "airlineSelection", "airlineCombo", "airlineDropdownButton",
    "airlinePanel", "airlineSearchInput", "airlineList",
    "addAirlineInput", "addAirlineButton", "notifyEnabled", "notifyTime",
    "resultLimit", "applySettingsButton", "revertSettingsButton", "queryButton",
    "queryStatus", "resultsList",
  ];
  const elements = {};
  const docListeners = {};
  const document = {
    getElementById(id) { return elements[id] || null; },
    addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
    createElement(tag) {
      const el = makeElement(tag);
      el.ownerDocument = document;
      return el;
    },
    _dispatchClick(event) {
      (docListeners.click || []).forEach((fn) => fn(event));
    },
  };
  ids.forEach((id) => {
    elements[id] = makeElement(id);
    elements[id].id = id;
    elements[id].ownerDocument = document;
  });
  elements.destinationCombo.appendChild(elements.destinationInput);
  elements.destinationCombo.appendChild(elements.destinationClearButton);
  elements.destinationCombo.appendChild(elements.destinationList);
  elements.destinationClearButton.hidden = true;
  elements.limitAirlinesCheckbox.checked = false;
  elements.airlineFilterSection.hidden = true;
  elements.airlineFilterSection.appendChild(elements.airlineSelection);
  elements.airlineFilterSection.appendChild(elements.airlineCombo);
  elements.airlineFilterSection.appendChild(elements.addAirlineInput);
  elements.airlineFilterSection.appendChild(elements.addAirlineButton);
  elements.airlineCombo.appendChild(elements.airlineDropdownButton);
  elements.airlineCombo.appendChild(elements.airlinePanel);
  elements.airlinePanel.appendChild(elements.airlineSearchInput);
  elements.airlinePanel.appendChild(elements.airlineList);
  elements.airlineDropdownButton.setAttribute("aria-expanded", "false");
  elements.airlinePanel.hidden = true;
  elements.airlineList.hidden = true;
  const storageMap = new Map();
  if (opts.stored) storageMap.set("travelbot.lineWeb.longToken", opts.stored);
  const storage = {
    getItem(key) { return storageMap.has(key) ? storageMap.get(key) : null; },
    setItem(key, value) { storageMap.set(key, String(value)); },
    removeItem(key) { storageMap.delete(key); },
  };
  const historyCalls = [];
  const location = {
    hash: opts.hash || "",
    pathname: "/line/settings",
    search: "",
  };
  let nextTimerId = 1;
  let timers = [];
  function fakeSetTimeout(fn, delay) {
    const id = nextTimerId;
    nextTimerId += 1;
    timers.push({ id, fn, delay, cleared: false });
    return id;
  }
  function fakeClearTimeout(id) {
    const timer = timers.find((item) => item.id === id);
    if (timer) timer.cleared = true;
  }
  const window = {
    localStorage: storage,
    location,
    history: {
      replaceState() {
        historyCalls.push(Array.from(arguments));
        location.hash = "";
      },
    },
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
  };
  if (opts.baseUrl) window.location = Object.assign(window.location, opts.baseUrl);
  const context = {
    window,
    document,
    fetch: fetchImpl,
    URL,
    URLSearchParams,
    console,
    Promise,
    navigator: {},
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
  };
  context.globalThis = context;
  vm.createContext(context);
  vm.runInContext(logicCode, context);
  window.TravelBotLogic = context.TravelBotLogic;
  vm.runInContext(code, context);
  async function fire() {
    const fns = docListeners.DOMContentLoaded || [];
    await Promise.all(fns.map((fn) => fn()));
    await flush(0);
  }
  function runTimers() {
    const pending = timers.filter((timer) => !timer.cleared);
    timers = [];
    pending.forEach((timer) => timer.fn());
  }
  function pendingTimerCount() {
    return timers.filter((timer) => !timer.cleared).length;
  }
  function fireDocument(type, event) {
    (docListeners[type] || []).forEach((fn) => fn(event || {
      preventDefault() {},
      target: null,
      currentTarget: null,
    }));
  }
  return {
    elements, window, historyCalls, storage, fire, runTimers,
    pendingTimerCount, document, fireDocument,
  };
}

function bootstrapFetch(calls, savedBodies, options) {
  const opts = options || {};
  let getCount = 0;
  return async function fetchImpl(url, init) {
    const method = (init && init.method) || "GET";
    const headers = (init && init.headers) || {};
    const body = init && init.body !== undefined ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, headers, body });
    if (url === "/api/line-web/token/exchange") {
      return { ok: true, status: 200, json: async () => ({ token: "long-token" }) };
    }
    if (url === "/api/line-web/settings" && method === "GET") {
      getCount += 1;
      if (opts.getImpl) return opts.getImpl(getCount);
      return { ok: true, status: 200, json: async () => settingsData() };
    }
    if (url === "/api/line-web/settings" && method === "PUT") {
      savedBodies.push(body);
      if (opts.putImpl) return opts.putImpl(body);
      const resultLimit = body.result_limit === undefined
        ? 5
        : body.result_limit;
      const notify = body.notify.enabled
        ? { enabled: true, time: body.notify.time }
        : { enabled: false, time: null };
      return {
        ok: true,
        status: 200,
        json: async () => settingsData({
          destination: body.destination,
          date_start: body.date_start,
          date_end: body.date_end,
          airlines: body.airlines,
          max_stops: body.max_stops,
          source: body.source,
          result_limit: resultLimit,
          notify,
        }),
      };
    }
    if (url === "/api/line-web/query") {
      if (opts.queryImpl) return opts.queryImpl();
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: "results",
          offers: [{
            origin: "TPE",
            destination: "FUK",
            departure_date: "2026-12-24",
            return_date: "2026-12-31",
            departure_time: "08:30:00",
            arrival_time: "12:00:00",
            duration_minutes: 210,
            total_price_twd: 16780,
            stops: 0,
            booking_url: "https://www.google.com/travel/flights/search?x=1",
            source: "Google Flights",
            queried_at: "2026-12-23T09:00:00+08:00",
            airline: "台灣虎航",
            airline_code: "IT",
          }],
          failed_dates: [],
        }),
      };
    }
    throw new Error("unexpected request " + method + " " + url);
  };
}
"""


class WebSettingsJsTests(unittest.TestCase):
    """Node DOM-stub checks for the draft/apply/revert/toast settings page."""

    def _run(self, script: str) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required for JS settings tests")
        result = subprocess.run(
            [node, "-e", HARNESS + script, str(SETTINGS_JS), str(LOGIC_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_bootstrap_exchange_auth_errors_and_rendering(self) -> None:
        self._run(r"""
(async () => {
  // Missing token: channel-neutral auth error, no request.
  {
    let called = false;
    const env = makeEnv(async () => { called = true; throw new Error("no"); });
    await env.fire();
    assert.strictEqual(called, false);
    assert.strictEqual(env.elements.authError.hidden, false);
    assert.strictEqual(env.elements.app.hidden, true);
    assert.match(env.elements.authErrorMessage.textContent, /聊天室/);
    assert.match(env.elements.authErrorMessage.textContent, /LINE/);
    assert.match(env.elements.authErrorMessage.textContent, /Telegram/);
  }

  // Network failure during exchange keeps fragment and shows retry message.
  {
    const env = makeEnv(
      async () => { throw new Error("offline"); },
      { hash: "#token=short-token" }
    );
    await env.fire();
    assert.strictEqual(env.historyCalls.length, 0);
    assert.strictEqual(env.window.location.hash, "#token=short-token");
    assert.strictEqual(env.elements.authError.hidden, false);
    assert.strictEqual(env.elements.bootStatus.hidden, true);
    assert.match(env.elements.authErrorMessage.textContent, /無法連線/);
  }

  // Reused/expired short token without stored long token: neutral message.
  {
    const env = makeEnv(
      async () => ({ ok: false, status: 401, json: async () => ({ error: "invalid_token" }) }),
      { hash: "#token=used-token" }
    );
    await env.fire();
    assert.strictEqual(env.elements.authError.hidden, false);
    assert.match(env.elements.authErrorMessage.textContent, /聊天室/);
    assert.match(env.elements.authErrorMessage.textContent, /LINE/);
    assert.match(env.elements.authErrorMessage.textContent, /Telegram/);
  }

  // Successful bootstrap exchanges, clears hash, renders all server values.
  {
    const calls = [];
    const savedBodies = [];
    const env = makeEnv(bootstrapFetch(calls, savedBodies), {
      hash: "#token=short-token",
    });
    await env.fire();
    assert.strictEqual(env.historyCalls.length, 1);
    assert.strictEqual(env.window.location.hash, "");
    assert.strictEqual(
      env.storage.getItem("travelbot.lineWeb.longToken"), "long-token"
    );
    assert.strictEqual(env.elements.app.hidden, false);
    assert.strictEqual(env.elements.bootStatus.hidden, true);
    assert.strictEqual(env.elements.destinationInput.value, "日本・福岡機場（FUK）");
    assert.strictEqual(env.elements.startDate.value, "2026-12-24");
    assert.strictEqual(env.elements.endDate.value, "2026-12-31");
    assert.strictEqual(env.elements.startDate.min, "2026-12-23");
    assert.strictEqual(env.elements.endDate.min, "2026-12-24");
    assert.strictEqual(env.elements.startDate.max, "");
    assert.strictEqual(env.elements.endDate.max, "");
    assert.strictEqual(env.elements.notifyEnabled.checked, false);
    assert.strictEqual(env.elements.notifyTime.value, "");
    assert.strictEqual(
      env.elements.routeSummary.textContent,
      "目前航線：TPE ⇄ 日本・福岡機場（FUK）"
    );
    const chipTexts = env.elements.airlineSelection.children.map((c) => c.textContent);
    assert.ok(chipTexts.includes("中華航空（CI）"));
    assert.ok(chipTexts.includes("長榮航空（BR）"));
    assert.strictEqual(calls.length, 2);
    assert.ok(calls.every(
      (call) => call.headers["ngrok-skip-browser-warning"] === "1"
    ));
  }

  // Stored token valid, but GET 401: clears stored token and shows neutral error.
  {
    const env = makeEnv(
      async () => ({ ok: false, status: 401, json: async () => ({ error: "unauthorized" }) }),
      { stored: "old-token" }
    );
    await env.fire();
    assert.strictEqual(env.storage.getItem("travelbot.lineWeb.longToken"), null);
    assert.strictEqual(env.elements.authError.hidden, false);
    assert.match(env.elements.authErrorMessage.textContent, /聊天室/);
    assert.match(env.elements.authErrorMessage.textContent, /LINE/);
    assert.match(env.elements.authErrorMessage.textContent, /Telegram/);
  }
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_draft_edit_whole_form_apply_and_toast_dismiss(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies), {
    hash: "#token=short-token",
  });
  await env.fire();
  assert.strictEqual(calls.length, 2);

  // Edits are draft-only: no API request is sent.
  env.elements.destinationInput.value = " kix ";
  env.elements.startDate.value = "2028-01-01";
  fireEvent(env.elements.startDate, "change");
  assert.strictEqual(env.elements.endDate.value, "2028-01-01");
  assert.strictEqual(env.elements.endDate.min, "2028-01-01");
  env.elements.endDate.value = "2030-01-01";
  fireEvent(env.elements.endDate, "change");

  // Airline multi-select dropdown: trigger opens without focusing input.
  assert.strictEqual(env.elements.airlinePanel.hidden, true);
  env.elements.airlineDropdownButton.click();
  assert.strictEqual(env.elements.airlinePanel.hidden, false);
  assert.strictEqual(env.elements.airlineList.hidden, false);
  assert.strictEqual(env.elements.airlineDropdownButton.attrs["aria-expanded"], "true");
  assert.strictEqual(env.elements.airlineSearchInput.attrs["aria-expanded"], "true");
  assert.strictEqual(focusCalls, 0);
  env.elements.airlineSearchInput.value = "長榮";
  fireEvent(env.elements.airlineSearchInput, "input");
  assert.strictEqual(buttons(env.elements.airlineList).length, 1);
  assert.match(buttons(env.elements.airlineList)[0].textContent, /長榮航空（BR）/);
  buttons(env.elements.airlineList)[0].click();
  assert.strictEqual(env.elements.airlinePanel.hidden, false);
  assert.strictEqual(env.elements.airlineDropdownButton.attrs["aria-expanded"], "true");
  let chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(!chips.some((text) => text.includes("BR")));
  env.elements.airlineSearchInput.value = "";
  fireEvent(env.elements.airlineSearchInput, "input");
  const brButton = findButton(env.elements.airlineList, "長榮航空（BR）");
  brButton.click();
  assert.strictEqual(env.elements.airlinePanel.hidden, false);
  chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(chips.some((text) => text.includes("BR")));

  env.elements.addAirlineInput.value = " zz ";
  env.elements.addAirlineButton.click();
  assert.strictEqual(env.elements.addAirlineInput.value, "");
  assert.strictEqual(env.elements.airlinePanel.hidden, false);
  chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(chips.includes("ZZ"));

  env.elements.notifyEnabled.checked = true;
  env.elements.notifyTime.value = " 10:30 ";
  assert.strictEqual(calls.length, 2, "draft edits must not save");

  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.deepStrictEqual(savedBodies[0], {
    destination: "KIX",
    date_start: "2028-01-01",
    date_end: "2030-01-01",
    airlines: ["BR", "CI", "CX", "IT", "JL", "JX", "ZZ"],
    max_stops: null,
    source: "skyscanner",
    result_limit: 5,
    notify: { enabled: true, time: "10:30" },
  });
  const putCall = calls.find((call) => call.method === "PUT");
  assert.ok(putCall);
  assert.strictEqual(putCall.url, "/api/line-web/settings");
  assert.strictEqual(putCall.headers.Authorization, "Bearer long-token");
  assert.strictEqual(
    env.elements.destinationInput.value,
    "日本・關西國際機場（KIX）"
  );
  assert.strictEqual(env.elements.startDate.value, "2028-01-01");
  assert.strictEqual(env.elements.endDate.value, "2030-01-01");
  assert.strictEqual(env.elements.notifyEnabled.checked, true);
  assert.strictEqual(env.elements.notifyTime.value, "10:30");
  assert.ok(
    env.elements.airlineSelection.children.some((c) => c.textContent === "ZZ")
  );
  assert.strictEqual(env.elements.toastSuccess.classList.contains("is-visible"), true);
  assert.strictEqual(env.elements.toastSuccess.textContent, "設定已套用。");
  assert.strictEqual(env.elements.applySettingsButton.disabled, false);
  assert.strictEqual(env.elements.revertSettingsButton.disabled, false);
  assert.strictEqual(focusCalls, 0);

  env.runTimers();
  assert.strictEqual(env.elements.toastSuccess.classList.contains("is-visible"), false);
  assert.strictEqual(env.elements.toastSuccess.textContent, "");
  assert.strictEqual(focusCalls, 0);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_apply_validation_server_failure_and_pending_guard(self) -> None:
        self._run(r"""
(async () => {
  let putImpl = null;
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      putImpl: async (body) => putImpl(body),
    }),
    { stored: "long-token" }
  );
  await env.fire();
  const initialCalls = calls.length;
  env.elements.notifyEnabled.checked = true;
  env.elements.notifyTime.value = "10:30";

  // Invalid destination: no request, error toast, all draft preserved.
  env.elements.destinationInput.value = "XX";
  env.elements.addAirlineInput.value = "zz";
  env.elements.addAirlineButton.click();
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(calls.length, initialCalls);
  assert.match(env.elements.toastError.textContent, /目的地需為 3 碼/);
  assert.strictEqual(env.elements.toastError.classList.contains("is-visible"), true);
  assert.strictEqual(env.elements.destinationInput.value, "XX");
  assert.ok(
    env.elements.airlineSelection.children.some((c) => c.textContent === "ZZ")
  );

  // Invalid notify time while enabled.
  env.elements.destinationInput.value = "KIX";
  env.elements.notifyTime.value = "9:00";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(calls.length, initialCalls);
  assert.match(env.elements.toastError.textContent, /時間格式需為 HH:MM/);

  // Invalid dates client-side.
  env.elements.notifyTime.value = "10:30";
  env.elements.startDate.value = "2027-03-10";
  env.elements.endDate.value = "2027-03-09";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(calls.length, initialCalls);
  assert.match(env.elements.toastError.textContent, /出發日不得晚於回程日/);

  env.elements.startDate.value = "2026-12-22";
  env.elements.endDate.value = "2026-12-25";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(calls.length, initialCalls);
  assert.match(env.elements.toastError.textContent, /出發日不得早於今天/);

  // Server validation error (400) and 500/network keep draft.
  env.elements.startDate.value = "2026-12-24";
  env.elements.endDate.value = "2026-12-31";
  putImpl = async () => ({
    ok: false,
    status: 400,
    json: async () => ({
      error: "invalid_request",
      field: "destination",
      message: "伺服器拒絕此設定",
    }),
  });
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.match(env.elements.toastError.textContent, /伺服器拒絕此設定/);
  assert.strictEqual(env.elements.destinationInput.value, "KIX");
  assert.strictEqual(env.elements.applySettingsButton.disabled, false);

  putImpl = async () => ({ ok: false, status: 500, json: async () => ({ error: "internal_error" }) });
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.match(env.elements.toastError.textContent, /套用失敗/);
  assert.strictEqual(savedBodies.length, 2);

  putImpl = async () => { throw new Error("offline"); };
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.match(env.elements.toastError.textContent, /套用失敗/);
  assert.strictEqual(savedBodies.length, 3);

  // Pending apply disables buttons and prevents duplicate PUTs.
  let resolveApply;
  putImpl = (body) => new Promise((resolve) => {
    resolveApply = resolve;
  });
  env.elements.applySettingsButton.click();
  env.elements.applySettingsButton.click();
  await flush(0);
  assert.strictEqual(savedBodies.length, 4);
  assert.strictEqual(env.elements.applySettingsButton.disabled, true);
  assert.strictEqual(env.elements.revertSettingsButton.disabled, true);
  resolveApply({
    ok: true,
    status: 200,
    json: async () => settingsData({
      destination: "KIX",
      date_start: "2026-12-24",
      date_end: "2026-12-31",
      airlines: ["BR", "CI", "CX", "IT", "JL", "JX", "ZZ"],
      notify: { enabled: true, time: "10:30" },
    }),
  });
  await flush(10);
  assert.strictEqual(savedBodies.length, 4);
  assert.strictEqual(env.elements.applySettingsButton.disabled, false);
  assert.strictEqual(env.elements.toastSuccess.textContent, "設定已套用。");

  // Separate error toast was not overwritten by the success toast.
  assert.strictEqual(env.elements.toastError.classList.contains("is-visible"), true);
  env.runTimers();
  assert.strictEqual(env.elements.toastSuccess.classList.contains("is-visible"), false);
  assert.strictEqual(env.elements.toastError.classList.contains("is-visible"), false);
  assert.strictEqual(focusCalls, 0);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_revert_reloads_server_and_query_requires_no_draft(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  let getImpl = async () => ({
    ok: true,
    status: 200,
    json: async () => settingsData(),
  });
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, { getImpl: async (count) => getImpl(count) }),
    { stored: "long-token" }
  );
  await env.fire();
  assert.strictEqual(calls.length, 1);

  env.elements.destinationInput.value = "KIX";
  env.elements.notifyEnabled.checked = true;
  env.elements.notifyTime.value = "10:30";

  // Revert re-fetches current server values (even if changed elsewhere).
  getImpl = async () => ({
    ok: true,
    status: 200,
    json: async () => settingsData({
      destination: "NRT",
      date_start: "2027-01-05",
      date_end: "2027-01-12",
      airlines: ["CI", "JL"],
      notify: { enabled: true, time: "08:00" },
    }),
  });
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(calls.length, 2);
  assert.strictEqual(calls[1].method, "GET");
  assert.strictEqual(env.elements.destinationInput.value, "NRT");
  assert.strictEqual(env.elements.startDate.value, "2027-01-05");
  assert.strictEqual(env.elements.endDate.value, "2027-01-12");
  assert.strictEqual(env.elements.notifyEnabled.checked, true);
  assert.strictEqual(env.elements.notifyTime.value, "08:00");
  const chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.deepStrictEqual(chips, ["中華航空（CI）", "日本航空（JL）"]);
  assert.strictEqual(env.elements.toastSuccess.textContent, "已還原為目前儲存的設定。");
  assert.strictEqual(savedBodies.length, 0);
  env.runTimers();

  // Dirty draft blocks immediate query without any query request.
  env.elements.destinationInput.value = "KIX";
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(!calls.some((call) => call.url === "/api/line-web/query"));
  assert.match(env.elements.toastError.textContent, /尚未套用/);
  assert.strictEqual(env.elements.queryStatus.textContent, "");

  // Revert failure keeps draft and shows error toast.
  getImpl = async () => { throw new Error("offline"); };
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.match(env.elements.toastError.textContent, /無法取得目前設定/);
  assert.strictEqual(env.elements.destinationInput.value, "KIX");

  // Successful revert then query uses saved settings; status stays in results area.
  getImpl = async () => ({
    ok: true,
    status: 200,
    json: async () => settingsData({ destination: "FUK" }),
  });
  env.elements.revertSettingsButton.click();
  await flush(10);
  env.runTimers();
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(calls.some((call) => call.url === "/api/line-web/query" && call.method === "POST"));
  assert.strictEqual(env.elements.queryStatus.textContent, "共 1 筆結果");
  assert.strictEqual(env.elements.resultsList.children.length, 1);
  assert.strictEqual(env.elements.toastSuccess.classList.contains("is-visible"), false);
  assert.strictEqual(env.elements.toastSuccess.textContent, "");
  assert.doesNotMatch(env.elements.toastError.textContent, /共 1 筆/);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_airlines_multiselect_dates_and_disabled_notify(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies), {
    stored: "long-token",
  });
  await env.fire();
  const initialCalls = calls.length;

  // Destination combobox search/select only updates the draft.
  fireEvent(env.elements.destinationInput, "focus");
  assert.strictEqual(env.elements.destinationList.hidden, false);
  env.elements.destinationInput.value = "關西";
  fireEvent(env.elements.destinationInput, "input");
  const destinationButtons = buttons(env.elements.destinationList);
  assert.strictEqual(destinationButtons.length, 1);
  assert.match(destinationButtons[0].textContent, /KIX/);
  destinationButtons[0].click();
  assert.strictEqual(
    env.elements.destinationInput.value,
    "日本・關西國際機場（KIX）"
  );
  assert.strictEqual(env.elements.destinationList.hidden, true);
  assert.strictEqual(calls.length, initialCalls);
  env.elements.destinationInput.value = "FUK";

  // Search filters and toggles do not save until Apply.
  env.elements.airlineDropdownButton.click();
  assert.strictEqual(env.elements.airlinePanel.hidden, false);
  assert.strictEqual(focusCalls, 0);
  env.elements.airlineSearchInput.value = "中華";
  fireEvent(env.elements.airlineSearchInput, "input");
  assert.strictEqual(buttons(env.elements.airlineList).length, 1);
  buttons(env.elements.airlineList)[0].click();
  assert.ok(!env.elements.airlineSelection.children.some(
    (c) => c.textContent.includes("CI")
  ));
  assert.strictEqual(env.elements.airlinePanel.hidden, false);
  env.elements.airlineSearchInput.value = "";
  fireEvent(env.elements.airlineSearchInput, "input");
  assert.strictEqual(calls.length, initialCalls);

  // Remove down to the last airline; trying to remove the last shows error.
  while (env.elements.airlineSelection.children.length > 1) {
    const selected = findButton(env.elements.airlineList, "✓");
    selected.click();
  }
  assert.strictEqual(env.elements.airlineSelection.children.length, 1);
  findButton(env.elements.airlineList, "✓").click();
  assert.strictEqual(env.elements.airlineSelection.children.length, 1);
  assert.match(env.elements.toastError.textContent, /至少需保留 1 家航空公司/);
  assert.strictEqual(env.elements.airlinePanel.hidden, false);

  // Invalid (including over-2-character) and duplicate custom codes.
  env.elements.addAirlineInput.value = "c";
  env.elements.addAirlineButton.click();
  assert.match(env.elements.toastError.textContent, /2 碼英數/);
  env.elements.addAirlineInput.value = "ABC";
  env.elements.addAirlineButton.click();
  assert.match(env.elements.toastError.textContent, /2 碼英數/);
  env.elements.addAirlineInput.value = " 9c ";
  env.elements.addAirlineButton.click();
  let chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(chips.includes("9C"));
  env.elements.addAirlineInput.value = "9c";
  env.elements.addAirlineButton.click();
  assert.match(env.elements.toastError.textContent, /已在清單中/);
  assert.strictEqual(calls.length, initialCalls);
  env.runTimers();

  // Dates: start later than end auto-adjusts; no upper caps.
  env.elements.startDate.value = "2027-06-01";
  fireEvent(env.elements.startDate, "change");
  assert.strictEqual(env.elements.endDate.value, "2027-06-01");
  assert.strictEqual(env.elements.endDate.min, "2027-06-01");
  env.elements.endDate.value = "2030-01-01";
  fireEvent(env.elements.endDate, "change");
  assert.strictEqual(calls.length, initialCalls);

  // Disabled notify ignores invalid time; far-future dates and custom airline apply.
  env.elements.notifyEnabled.checked = false;
  env.elements.notifyTime.value = "ab:cd";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.deepStrictEqual(savedBodies[0].notify, { enabled: false });
  assert.strictEqual(savedBodies[0].result_limit, 5);
  assert.strictEqual(savedBodies[0].date_start, "2027-06-01");
  assert.strictEqual(savedBodies[0].date_end, "2030-01-01");
  assert.ok(savedBodies[0].airlines.includes("9C"));
  assert.strictEqual(env.elements.notifyTime.value, "");
  assert.strictEqual(env.elements.toastSuccess.textContent, "設定已套用。");
  env.runTimers();

  // While notify is disabled, editing the time field is still an unsaved draft.
  env.elements.notifyTime.value = "10:00";
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(!calls.some((call) => call.url === "/api/line-web/query"));
  assert.match(env.elements.toastError.textContent, /尚未套用/);
  assert.strictEqual(env.elements.notifyTime.value, "10:00");
  env.runTimers();

  // Blank return date: start change keeps it blank; Apply shows validation error.
  env.elements.endDate.value = "";
  fireEvent(env.elements.endDate, "change");
  env.elements.startDate.value = "2027-07-01";
  fireEvent(env.elements.startDate, "change");
  assert.strictEqual(env.elements.endDate.value, "");
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.match(env.elements.toastError.textContent, /日期格式需為 YYYY-MM-DD/);
  assert.strictEqual(env.elements.endDate.value, "");
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC1_AC2_destination_labels_search_and_code_apply(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies), {
    stored: "long-token",
  });
  await env.fire();
  assert.strictEqual(
    env.elements.destinationInput.value,
    "日本・福岡機場（FUK）"
  );
  assert.strictEqual(
    env.elements.routeSummary.textContent,
    "目前航線：TPE ⇄ 日本・福岡機場（FUK）"
  );

  // Focusing the field with the current full-name label lists all airports.
  fireEvent(env.elements.destinationInput, "focus");
  assert.strictEqual(env.elements.destinationList.hidden, false);
  assert.deepStrictEqual(
    buttons(env.elements.destinationList).map((b) => b.textContent),
    [
      "日本・福岡機場（FUK）",
      "德國・法蘭克福機場（FRA）",
      "日本・關西國際機場（KIX）",
    ]
  );

  // Search covers code/zh/en/country with multi-term AND matching.
  env.elements.destinationInput.value = "kix";
  fireEvent(env.elements.destinationInput, "input");
  assert.deepStrictEqual(
    buttons(env.elements.destinationList).map((b) => b.textContent),
    ["日本・關西國際機場（KIX）"]
  );
  env.elements.destinationInput.value = "KANSAI";
  fireEvent(env.elements.destinationInput, "input");
  assert.strictEqual(buttons(env.elements.destinationList).length, 1);
  env.elements.destinationInput.value = "fuk 福岡";
  fireEvent(env.elements.destinationInput, "input");
  assert.deepStrictEqual(
    buttons(env.elements.destinationList).map((b) => b.textContent),
    ["日本・福岡機場（FUK）"]
  );
  env.elements.destinationInput.value = "日本";
  fireEvent(env.elements.destinationInput, "input");
  assert.deepStrictEqual(
    buttons(env.elements.destinationList).map((b) => b.textContent),
    ["日本・福岡機場（FUK）", "日本・關西國際機場（KIX）"]
  );
  env.elements.destinationInput.value = "德國";
  fireEvent(env.elements.destinationInput, "input");
  assert.deepStrictEqual(
    buttons(env.elements.destinationList).map((b) => b.textContent),
    ["德國・法蘭克福機場（FRA）"]
  );
  env.elements.destinationInput.value = "日本 關西";
  fireEvent(env.elements.destinationInput, "input");
  assert.deepStrictEqual(
    buttons(env.elements.destinationList).map((b) => b.textContent),
    ["日本・關西國際機場（KIX）"]
  );
  env.elements.destinationInput.value = "zzz";
  fireEvent(env.elements.destinationInput, "input");
  assert.match(
    env.elements.destinationList.children[0].textContent,
    /找不到符合的機場/
  );

  // Selecting an option displays the full label and PUT sends only the code.
  env.elements.destinationInput.value = "關西";
  fireEvent(env.elements.destinationInput, "input");
  buttons(env.elements.destinationList)[0].click();
  assert.strictEqual(
    env.elements.destinationInput.value,
    "日本・關西國際機場（KIX）"
  );
  assert.strictEqual(env.elements.destinationList.hidden, true);
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.strictEqual(savedBodies[0].destination, "KIX");
  assert.strictEqual(
    env.elements.routeSummary.textContent,
    "目前航線：TPE ⇄ 日本・關西國際機場（KIX）"
  );

  // Unknown IATA code is accepted as a code and displayed as the code.
  env.elements.destinationInput.value = " xyz ";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 2);
  assert.strictEqual(savedBodies[1].destination, "XYZ");
  assert.strictEqual(env.elements.destinationInput.value, "XYZ");
  assert.strictEqual(
    env.elements.routeSummary.textContent,
    "目前航線：TPE ⇄ XYZ"
  );

  // Revert reloads the server value as its full label.
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(
    env.elements.destinationInput.value,
    "日本・福岡機場（FUK）"
  );

  // Arbitrary text that merely ends with a 3-letter code in parentheses is
  // not a valid display label; validation must still reject it.
  env.elements.destinationInput.value = "foo(KIX)";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 2);
  assert.match(env.elements.toastError.textContent, /目的地需為 3 碼/);
  assert.strictEqual(env.elements.destinationInput.value, "foo(KIX)");
  env.elements.destinationInput.value = "日本・福岡機場（TPE）";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 2);
  assert.match(env.elements.toastError.textContent, /目的地需為 3 碼/);
  env.elements.destinationInput.value = "日本・福岡機場（FUK）";

  // Selecting the already-saved destination does not count as a draft change.
  fireEvent(env.elements.destinationInput, "focus");
  findButton(env.elements.destinationList, "日本・福岡機場（FUK）").click();
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(calls.some((call) => call.url === "/api/line-web/query"));
  assert.strictEqual(focusCalls, 0);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC3_airline_trigger_opens_without_focus_and_closes(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies), {
    stored: "long-token",
  });
  await env.fire();
  const trigger = env.elements.airlineDropdownButton;
  const panel = env.elements.airlinePanel;
  const list = env.elements.airlineList;
  const search = env.elements.airlineSearchInput;
  assert.strictEqual(panel.hidden, true);
  assert.strictEqual(list.hidden, true);
  assert.strictEqual(trigger.attrs["aria-expanded"], "false");
  assert.strictEqual(focusCalls, 0);

  trigger.click();
  assert.strictEqual(panel.hidden, false);
  assert.strictEqual(list.hidden, false);
  assert.strictEqual(trigger.attrs["aria-expanded"], "true");
  assert.strictEqual(search.attrs["aria-expanded"], "true");
  assert.strictEqual(focusCalls, 0);
  env.fireDocument("click", { target: trigger, preventDefault() {} });
  assert.strictEqual(panel.hidden, false);

  // Tapping the search field inside the panel is user-initiated; selecting
  // multiple airlines keeps the panel open and aria-expanded in sync.
  fireEvent(search, "focus");
  assert.strictEqual(focusCalls, 0);
  findButton(list, "中華航空（CI）").click();
  assert.strictEqual(panel.hidden, false);
  assert.strictEqual(trigger.attrs["aria-expanded"], "true");
  assert.strictEqual(
    env.elements.airlineSelection.children.some(
      (chip) => chip.textContent === "中華航空（CI）"
    ),
    false
  );

  // Real browser clicks bubble to document; adding a custom airline from its
  // controls outside the panel must not collapse the panel.
  env.elements.addAirlineInput.click();
  assert.strictEqual(panel.hidden, false);
  env.elements.addAirlineInput.value = "9c";
  env.elements.addAirlineButton.click();
  assert.strictEqual(panel.hidden, false);
  assert.strictEqual(trigger.attrs["aria-expanded"], "true");
  assert.strictEqual(
    env.elements.airlineSelection.children.some(
      (chip) => chip.textContent === "9C"
    ),
    true
  );

  // Trigger toggles closed; Escape on the focused trigger also closes.
  trigger.click();
  assert.strictEqual(panel.hidden, true);
  assert.strictEqual(trigger.attrs["aria-expanded"], "false");
  trigger.click();
  fireEvent(trigger, "keydown", { key: "Escape" });
  assert.strictEqual(panel.hidden, true);
  assert.strictEqual(trigger.attrs["aria-expanded"], "false");
  assert.strictEqual(focusCalls, 0);

  // Escape/Enter on the search input close the panel as before.
  trigger.click();
  fireEvent(search, "keydown", { key: "Escape" });
  assert.strictEqual(panel.hidden, true);
  trigger.click();
  fireEvent(search, "keydown", { key: "Enter" });
  assert.strictEqual(panel.hidden, true);

  // Outside click closes; click inside (search field) keeps it open.
  trigger.click();
  env.fireDocument("click", { target: search, preventDefault() {} });
  assert.strictEqual(panel.hidden, false);
  env.fireDocument("click", {
    target: makeElement("div"),
    preventDefault() {},
  });
  assert.strictEqual(panel.hidden, true);
  assert.strictEqual(trigger.attrs["aria-expanded"], "false");
  assert.strictEqual(search.attrs["aria-expanded"], "false");

  // Search inside the panel still filters the multi-select list.
  trigger.click();
  search.value = "easy";
  fireEvent(search, "input");
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    ["easyJet（U2）"]
  );
  assert.strictEqual(focusCalls, 0);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC3_airline_search_finds_new_global_airlines(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies), {
    stored: "long-token",
  });
  await env.fire();
  const search = env.elements.airlineSearchInput;
  const list = env.elements.airlineList;
  env.elements.airlineDropdownButton.click();
  assert.strictEqual(env.elements.airlinePanel.hidden, false);

  search.value = "達美";
  fireEvent(search, "input");
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    ["達美航空（DL）"]
  );
  buttons(list)[0].click();
  let chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(chips.includes("達美航空（DL）"));

  search.value = "DELTA";
  fireEvent(search, "input");
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    ["✓ 達美航空（DL）"]
  );

  search.value = "神鷹";
  fireEvent(search, "input");
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    ["神鷹航空（DE）"]
  );
  buttons(list)[0].click();

  search.value = "Jet2";
  fireEvent(search, "input");
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    ["Jet2.com（LS）"]
  );
  buttons(list)[0].click();
  chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(chips.includes("神鷹航空（DE）"));
  assert.ok(chips.includes("Jet2.com（LS）"));

  search.value = "QANTAS";
  fireEvent(search, "input");
  assert.strictEqual(buttons(list).length, 0);
  assert.match(list.children[0].textContent, /找不到符合的航空公司/);
  assert.strictEqual(focusCalls, 0);
  assert.strictEqual(calls.length, 1);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC1_destination_clear_button_clears_and_opens_full_list_without_focus(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies), {
    stored: "long-token",
  });
  await env.fire();
  const initialCalls = calls.length;
  const input = env.elements.destinationInput;
  const clear = env.elements.destinationClearButton;
  const list = env.elements.destinationList;

  assert.strictEqual(input.value, "日本・福岡機場（FUK）");
  assert.strictEqual(clear.hidden, false);
  assert.strictEqual(list.hidden, true);
  assert.strictEqual(focusCalls, 0);

  // Clicking X clears the whole draft, hides X, opens all airports, and
  // neither focuses the input nor sends an API request.
  clear.click();
  assert.strictEqual(input.value, "");
  assert.strictEqual(clear.hidden, true);
  assert.strictEqual(list.hidden, false);
  assert.strictEqual(input.attrs["aria-expanded"], "true");
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    [
      "日本・福岡機場（FUK）",
      "德國・法蘭克福機場（FRA）",
      "日本・關西國際機場（KIX）",
    ]
  );
  assert.strictEqual(focusCalls, 0);
  assert.strictEqual(calls.length, initialCalls);

  // Typing shows X again and filters the list; selecting restores X and
  // closes the list.
  input.value = "kix";
  fireEvent(input, "input");
  assert.strictEqual(clear.hidden, false);
  assert.deepStrictEqual(
    buttons(list).map((b) => b.textContent),
    ["日本・關西國際機場（KIX）"]
  );
  buttons(list)[0].click();
  assert.strictEqual(input.value, "日本・關西國際機場（KIX）");
  assert.strictEqual(clear.hidden, false);
  assert.strictEqual(list.hidden, true);

  // Manually deleting all text hides X; focusing/opening lists all airports.
  input.value = "";
  fireEvent(input, "input");
  assert.strictEqual(clear.hidden, true);
  assert.strictEqual(list.hidden, false);
  assert.strictEqual(buttons(list).length, 3);

  // Clearing then applying is rejected client-side with no PUT.
  clear.click();
  assert.strictEqual(input.value, "");
  assert.strictEqual(clear.hidden, true);
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 0);
  assert.match(env.elements.toastError.textContent, /目的地需為 3 碼/);
  assert.strictEqual(focusCalls, 0);

  // Revert reloads the saved full label and shows X again.
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(input.value, "日本・福岡機場（FUK）");
  assert.strictEqual(clear.hidden, false);
  assert.strictEqual(calls.length, initialCalls + 1);
  assert.strictEqual(focusCalls, 0);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC6_web_results_show_transfer_tag_only_for_stops(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const baseOffer = {
    origin: "TPE",
    destination: "FUK",
    departure_date: "2026-12-24",
    return_date: "2026-12-31",
    departure_time: "08:30:00",
    arrival_time: "12:00:00",
    duration_minutes: 210,
    total_price_twd: 16780,
    booking_url: "https://www.google.com/travel/flights/search?x=1",
    source: "Google Flights",
    queried_at: "2026-12-23T09:00:00+08:00",
    airline: "台灣虎航",
    airline_code: "IT",
  };
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      queryImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          status: "results",
          offers: [
            Object.assign({}, baseOffer, { stops: 0 }),
            Object.assign({}, baseOffer, {
              stops: 1,
              airline: "中華航空",
              airline_code: "CI",
              total_price_twd: 15980,
            }),
            Object.assign({}, baseOffer, {
              stops: 2,
              airline: "長榮航空",
              airline_code: "BR",
              total_price_twd: 14980,
            }),
          ],
          failed_dates: [],
        }),
      }),
    }),
    { stored: "long-token" }
  );
  await env.fire();
  env.elements.queryButton.click();
  await flush(10);
  const cards = env.elements.resultsList.children;
  assert.strictEqual(cards.length, 3);
  function tags(card) {
    return card.children.filter((child) => child.className === "offer-tag");
  }
  assert.strictEqual(tags(cards[0]).length, 0);
  assert.strictEqual(tags(cards[1]).length, 1);
  assert.strictEqual(tags(cards[1])[0].textContent, "轉機 1 次");
  assert.match(cards[1].children[0].textContent, /中華航空/);
  assert.strictEqual(tags(cards[2]).length, 1);
  assert.strictEqual(tags(cards[2])[0].textContent, "轉機 2 次");
  assert.match(cards[2].children[0].textContent, /長榮航空/);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")


    def test_AC1_AC2_AC3_web_results_render_flight_times_as_hh_mm(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const baseOffer = {
    origin: "TPE",
    destination: "FUK",
    departure_date: "2026-12-24",
    return_date: "2026-12-31",
    departure_time: "08:30:00",
    arrival_time: "12:00:00",
    duration_minutes: 210,
    total_price_twd: 16780,
    booking_url: "https://www.google.com/travel/flights/search?x=1",
    source: "Google Flights",
    queried_at: "2026-12-23T09:00:00+08:00",
    airline: "台灣虎航",
    airline_code: "IT",
  };
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      queryImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          status: "results",
          offers: [
            Object.assign({}, baseOffer),
            Object.assign({}, baseOffer, {
              departure_time: "00:05:00",
              arrival_time: "23:59:00",
              duration_minutes: 45,
              total_price_twd: 15980,
            }),
            Object.assign({}, baseOffer, {
              departure_time: "",
              arrival_time: null,
              duration_minutes: 60,
              total_price_twd: 14980,
            }),
          ],
          failed_dates: [],
        }),
      }),
    }),
    { stored: "long-token" }
  );
  await env.fire();
  env.elements.queryButton.click();
  await flush(10);
  const cards = env.elements.resultsList.children;
  assert.strictEqual(cards.length, 3);
  function offerLines(card) {
    return card.children.filter((child) => child.className === "offer-line");
  }
  assert.strictEqual(offerLines(cards[0]).length, 3);
  assert.strictEqual(offerLines(cards[0])[0].textContent, "TPE ⇄ FUK");
  assert.strictEqual(
    offerLines(cards[0])[1].textContent,
    "去程 2026-12-24｜08:30–12:00（3 小時 30 分）"
  );
  assert.strictEqual(offerLines(cards[0])[2].textContent, "回程 2026-12-31");
  assert.strictEqual(
    offerLines(cards[1])[1].textContent,
    "去程 2026-12-24｜00:05–23:59（45 分）"
  );
  assert.strictEqual(
    offerLines(cards[2])[1].textContent,
    "去程 2026-12-24｜–（1 小時）"
  );
  let allText = "";
  walk(env.elements.resultsList, (node) => {
    allText += node.textContent || "";
  });
  assert.ok(!allText.includes("08:30:00"));
  assert.ok(!allText.includes("12:00:00"));
  assert.ok(!allText.includes("undefined"));
  assert.ok(!allText.includes("null"));
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC3_AC4_AC5_web_results_render_return_times_and_fallback(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const baseOffer = {
    origin: "TPE",
    destination: "FUK",
    departure_date: "2026-12-24",
    return_date: "2026-12-31",
    departure_time: "08:30:00",
    arrival_time: "12:00:00",
    duration_minutes: 210,
    total_price_twd: 16780,
    booking_url: "https://www.google.com/travel/flights/search?x=1",
    source: "Google Flights",
    queried_at: "2026-12-23T09:00:00+08:00",
    airline: "台灣虎航",
    airline_code: "IT",
  };
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      queryImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          status: "results",
          offers: [
            Object.assign({}, baseOffer, {
              return_departure_time: "14:00:00",
              return_arrival_time: "16:00:00",
              return_duration_minutes: 120,
              total_price_twd: 15780,
            }),
            Object.assign({}, baseOffer, {
              total_price_twd: 15880,
            }),
            Object.assign({}, baseOffer, {
              return_departure_time: "14:00:00",
              return_arrival_time: "16:00:00",
              return_duration_minutes: null,
              total_price_twd: 15980,
            }),
            Object.assign({}, baseOffer, {
              return_departure_time: null,
              return_arrival_time: null,
              return_duration_minutes: null,
              total_price_twd: 16080,
            }),
            Object.assign({}, baseOffer, {
              return_departure_time: "not-a-time",
              return_arrival_time: "16:00:00",
              return_duration_minutes: 120,
              total_price_twd: 16180,
            }),
            Object.assign({}, baseOffer, {
              return_departure_time: "14:00:00",
              return_arrival_time: "16:00:00",
              return_duration_minutes: -5,
              total_price_twd: 16280,
            }),
            Object.assign({}, baseOffer, {
              return_departure_time: "14:00:00",
              return_arrival_time: "16:00:00",
              return_duration_minutes: 0,
              total_price_twd: 16380,
            }),
          ],
          failed_dates: [],
        }),
      }),
    }),
    { stored: "long-token" }
  );
  await env.fire();
  env.elements.queryButton.click();
  await flush(10);
  const cards = env.elements.resultsList.children;
  assert.strictEqual(cards.length, 7);
  function offerLines(card) {
    return card.children.filter((child) => child.className === "offer-line");
  }
  assert.strictEqual(offerLines(cards[0]).length, 3);
  assert.strictEqual(
    offerLines(cards[0])[2].textContent,
    "回程 2026-12-31｜14:00–16:00（2 小時）"
  );
  for (let index = 1; index < cards.length; index += 1) {
    assert.strictEqual(
      offerLines(cards[index])[2].textContent,
      "回程 2026-12-31",
      `fallback card ${index}`
    );
  }
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC5_web_results_show_codeshare_tag_and_compact_fallback_parts(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const baseOffer = {
    origin: "TPE",
    destination: "FUK",
    departure_date: "2026-12-24",
    return_date: "2026-12-31",
    departure_time: "08:30:00",
    arrival_time: "12:00:00",
    duration_minutes: 210,
    total_price_twd: 16780,
    booking_url: "https://www.google.com/travel/flights/search?x=1",
    source: "Google Flights",
    queried_at: "2026-12-23T09:00:00+08:00",
    airline: "台灣虎航",
    airline_code: "IT",
  };
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      queryImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          status: "results",
          offers: [
            Object.assign({}, baseOffer, { airline_tag: "" }),
            Object.assign({}, baseOffer, {
              airline: "全日空航空",
              airline_code: "NH",
              airline_tag: "承攬：長榮航空",
              total_price_twd: 15980,
            }),
            Object.assign({}, baseOffer, {
              airline: "法國航空",
              airline_code: "AF",
              airline_tag: "承攬：中華航空",
              stops: 1,
              total_price_twd: 14980,
            }),
          ],
          failed_dates: [],
        }),
      }),
    }),
    { stored: "long-token" }
  );
  await env.fire();
  env.elements.queryButton.click();
  await flush(10);
  const cards = env.elements.resultsList.children;
  assert.strictEqual(cards.length, 3);
  function tags(card) {
    return card.children.filter((child) => child.className.includes("offer-tag"));
  }
  assert.strictEqual(tags(cards[0]).length, 0);
  assert.strictEqual(cards[0].children[0].textContent, "台灣虎航（IT）");

  const sharedTags = tags(cards[1]);
  assert.strictEqual(sharedTags.length, 1);
  assert.match(sharedTags[0].className, /offer-tag-codeshare/);
  assert.strictEqual(sharedTags[0].children[0].textContent, "承攬");
  assert.strictEqual(sharedTags[0].children[0].className, "offer-tag-prefix");
  assert.strictEqual(sharedTags[0].children[1].textContent, "：長榮航空");
  assert.strictEqual(sharedTags[0].children[1].className, "offer-tag-detail");
  assert.strictEqual(cards[1].children[0].textContent, "全日空航空（NH）");
  assert.ok(!cards[1].children[0].textContent.includes("承攬："));

  const bothTags = tags(cards[2]);
  assert.strictEqual(bothTags.length, 2);
  assert.strictEqual(bothTags[0].textContent, "轉機 1 次");
  assert.strictEqual(bothTags[1].children[0].textContent, "承攬");
  assert.strictEqual(bothTags[1].children[1].textContent, "：中華航空");
  assert.strictEqual(cards[2].children[0].textContent, "法國航空（AF）");
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC4_AC5_limit_checkbox_shows_airline_section_and_validates(
        self,
    ) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      getImpl: async () => ({
        ok: true,
        status: 200,
        json: async () => settingsData({ airlines: null }),
      }),
    }),
    { stored: "long-token" }
  );
  await env.fire();
  const checkbox = env.elements.limitAirlinesCheckbox;
  const section = env.elements.airlineFilterSection;
  assert.strictEqual(checkbox.checked, false);
  assert.strictEqual(section.hidden, true);
  assert.strictEqual(calls.length, 1);

  // Checking reveals the airline selector and stays draft-only.
  checkbox.checked = true;
  fireEvent(checkbox, "change");
  assert.strictEqual(section.hidden, false);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(
    env.elements.airlineSelection.children.filter(
      (child) => child.className === "airline-chip"
    ).length,
    0
  );

  // Applying with no airline selected is rejected client-side.
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 0);
  assert.match(env.elements.toastError.textContent, /至少需包含 1 家航空公司/);
  assert.strictEqual(checkbox.checked, true);
  assert.strictEqual(section.hidden, false);

  // Selecting one airline applies a restricted list.
  env.elements.airlineDropdownButton.click();
  const br = findButton(env.elements.airlineList, "長榮航空（BR）");
  assert.ok(br);
  br.click();
  assert.ok(env.elements.airlineSelection.children.some(
    (chip) => chip.textContent.includes("BR")
  ));
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.deepStrictEqual(savedBodies[0].airlines, ["BR"]);
  assert.strictEqual(checkbox.checked, true);
  assert.strictEqual(section.hidden, false);

  // Removing the last airline is blocked immediately by the existing guard.
  env.elements.airlineDropdownButton.click();
  findButton(env.elements.airlineList, "✓").click();
  assert.match(env.elements.toastError.textContent, /至少需保留 1 家航空公司/);
  const chips = env.elements.airlineSelection.children.map((c) => c.textContent);
  assert.ok(chips.some((text) => text.includes("BR")));
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 2);
  assert.deepStrictEqual(savedBodies[1].airlines, ["BR"]);
  assert.strictEqual(focusCalls, 0);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_AC6_uncheck_dirty_apply_null_visibility_and_revert(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies),
    { stored: "long-token" }
  );
  await env.fire();
  const checkbox = env.elements.limitAirlinesCheckbox;
  const section = env.elements.airlineFilterSection;
  assert.strictEqual(checkbox.checked, true);
  assert.strictEqual(section.hidden, false);
  assert.ok(env.elements.airlineSelection.children.some(
    (chip) => chip.textContent.includes("CI")
  ));

  // Unchecking hides the selector and makes the form dirty.
  checkbox.checked = false;
  fireEvent(checkbox, "change");
  assert.strictEqual(section.hidden, true);
  assert.strictEqual(calls.length, 1);
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(!calls.some((call) => call.url === "/api/line-web/query"));
  assert.match(env.elements.toastError.textContent, /尚未套用/);
  env.runTimers();

  // Revert restores the saved restriction, checkbox and selector.
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(checkbox.checked, true);
  assert.strictEqual(section.hidden, false);
  assert.ok(env.elements.airlineSelection.children.some(
    (chip) => chip.textContent.includes("CI")
  ));
  env.runTimers();

  // Uncheck + apply sends airlines:null and hides the selector.
  checkbox.checked = false;
  fireEvent(checkbox, "change");
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.strictEqual(savedBodies[0].airlines, null);
  assert.strictEqual(checkbox.checked, false);
  assert.strictEqual(section.hidden, true);
  env.runTimers();

  // With unrestricted saved, checking, picking an airline and unchecking
  // again is equivalent to the saved draft; query still runs.
  checkbox.checked = true;
  fireEvent(checkbox, "change");
  env.elements.airlineDropdownButton.click();
  findButton(env.elements.airlineList, "長榮航空（BR）").click();
  checkbox.checked = false;
  fireEvent(checkbox, "change");
  assert.strictEqual(section.hidden, true);
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(calls.some(
    (call) => call.url === "/api/line-web/query" && call.method === "POST"
  ));
  assert.strictEqual(env.elements.queryStatus.textContent, "共 1 筆結果");
  assert.strictEqual(savedBodies.length, 1);
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")


    def test_AC6_max_stops_dropdown_load_apply_revert_and_dirty_guard(
        self,
    ) -> None:
        self._run(r"""
(async () => {
  // Loaded values: null -> "", numeric 0/1/2 -> string value.
  for (const [serverValue, expected] of [
    [null, ""],
    [0, "0"],
    [1, "1"],
    [2, "2"],
  ]) {
    const calls = [];
    const savedBodies = [];
    const env = makeEnv(
      bootstrapFetch(calls, savedBodies, {
        getImpl: async () => ({
          ok: true, status: 200, json: async () => settingsData({ max_stops: serverValue }),
        }),
      }),
      { stored: "long-token" }
    );
    await env.fire();
    assert.strictEqual(env.elements.maxStops.value, expected);
  }

  const calls = [];
  const savedBodies = [];
  let savedMaxStops = 1;
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      getImpl: async () => ({
        ok: true, status: 200, json: async () => settingsData({ max_stops: savedMaxStops }),
      }),
      putImpl: async (body) => {
        savedMaxStops = body.max_stops;
        const notify = body.notify.enabled
          ? { enabled: true, time: body.notify.time }
          : { enabled: false, time: null };
        return {
          ok: true, status: 200,
          json: async () => settingsData({
            destination: body.destination,
            date_start: body.date_start,
            date_end: body.date_end,
            airlines: body.airlines,
            max_stops: body.max_stops,
            notify,
          }),
        };
      },
    }),
    { stored: "long-token" }
  );
  await env.fire();
  assert.strictEqual(env.elements.maxStops.value, "1");

  // Dirty maxStops blocks query until applied.
  env.elements.maxStops.value = "2";
  env.elements.queryButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 0);
  assert.ok(!calls.some((call) => call.url === "/api/line-web/query"));
  assert.match(env.elements.toastError.textContent, /尚未套用/);
  env.runTimers();

  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.strictEqual(savedBodies[0].max_stops, 2);
  assert.strictEqual(env.elements.maxStops.value, "2");
  assert.match(env.elements.toastSuccess.textContent, /設定已套用/);
  env.runTimers();

  // Revert restores the server's last applied value.
  env.elements.maxStops.value = "0";
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(env.elements.maxStops.value, "2");

  // Empty selection sends JSON null (unrestricted).
  env.elements.maxStops.value = "";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 2);
  assert.strictEqual(savedBodies[1].max_stops, null);
  assert.strictEqual(env.elements.maxStops.value, "");
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")


    def test_AC1_AC2_result_limit_dropdown_load_apply_revert_and_dirty(
        self,
    ) -> None:
        self._run(r"""
(async () => {
  for (const [serverValue, expected] of [
    [undefined, "5"],
    [null, "5"],
    [5, "5"],
    [10, "10"],
    [15, "15"],
    [20, "20"],
    [25, "25"],
    [7, "5"],
  ]) {
    const calls = [];
    const savedBodies = [];
    const env = makeEnv(
      bootstrapFetch(calls, savedBodies, {
        getImpl: async () => ({
          ok: true, status: 200,
          json: async () => settingsData({
            result_limit: serverValue,
            notify: { enabled: false, time: null },
          }),
        }),
      }),
      { stored: "long-token" }
    );
    await env.fire();
    assert.strictEqual(env.elements.resultLimit.value, expected);
  }

  // Legacy servers that only return notify.result_limit still load.
  {
    const calls = [];
    const savedBodies = [];
    const env = makeEnv(
      bootstrapFetch(calls, savedBodies, {
        getImpl: async () => {
          const payload = settingsData();
          delete payload.result_limit;
          payload.notify = { enabled: false, time: null, result_limit: 20 };
          return { ok: true, status: 200, json: async () => payload };
        },
      }),
      { stored: "long-token" }
    );
    await env.fire();
    assert.strictEqual(env.elements.resultLimit.value, "20");
  }

  const calls = [];
  const savedBodies = [];
  let savedLimit = 5;
  const env = makeEnv(
    bootstrapFetch(calls, savedBodies, {
      getImpl: async () => ({
        ok: true, status: 200,
        json: async () => settingsData({
          result_limit: savedLimit,
          notify: { enabled: false, time: null },
        }),
      }),
      putImpl: async (body) => {
        if (body.result_limit !== undefined) {
          savedLimit = body.result_limit;
        }
        const notify = body.notify.enabled
          ? { enabled: true, time: body.notify.time }
          : { enabled: false, time: null };
        return {
          ok: true, status: 200,
          json: async () => settingsData({
            destination: body.destination,
            date_start: body.date_start,
            date_end: body.date_end,
            airlines: body.airlines,
            max_stops: body.max_stops,
            source: body.source,
            result_limit: savedLimit,
            notify,
          }),
        };
      },
    }),
    { stored: "long-token" }
  );
  await env.fire();
  assert.strictEqual(env.elements.notifyEnabled.checked, false);
  assert.strictEqual(env.elements.resultLimit.value, "5");

  // Even with push disabled, changing the limit is a draft and blocks query.
  env.elements.resultLimit.value = "25";
  env.elements.queryButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 0);
  assert.ok(!calls.some((call) => call.url === "/api/line-web/query"));
  assert.match(env.elements.toastError.textContent, /尚未套用/);
  env.runTimers();

  // Apply sends top-level result_limit and notify without result_limit.
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.strictEqual(savedBodies[0].result_limit, 25);
  assert.deepStrictEqual(savedBodies[0].notify, { enabled: false });
  assert.strictEqual(env.elements.resultLimit.value, "25");
  assert.strictEqual(savedLimit, 25);
  assert.match(env.elements.toastSuccess.textContent, /設定已套用/);
  env.runTimers();

  // Revert restores the last applied server value.
  env.elements.resultLimit.value = "10";
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(env.elements.resultLimit.value, "25");

  // Invalid DOM value is rejected client-side.
  env.elements.resultLimit.value = "7";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.match(env.elements.toastError.textContent, /回傳筆數需為 5、10、15、20 或 25/);
  env.runTimers();
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")

    def test_source_selector_apply_dirty_guard_and_result_link_label(self) -> None:
        self._run(r"""
(async () => {
  const calls = [];
  const savedBodies = [];
  const env = makeEnv(bootstrapFetch(calls, savedBodies, {
    getImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => settingsData({
        source: savedBodies.length
          ? savedBodies[savedBodies.length - 1].source
          : "skyscanner",
      }),
    }),
    queryImpl: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        status: "results",
        offers: [{
          origin: "TPE",
          destination: "FUK",
          departure_date: "2026-12-24",
          return_date: "2026-12-31",
          departure_time: "12:00:00",
          arrival_time: "15:20:00",
          duration_minutes: 140,
          total_price_twd: 7213,
          stops: 0,
          booking_url: "https://www.skyscanner.com.tw/transport/flights/tpe/fuk/261230/270106/",
          source: "Skyscanner",
          queried_at: "2026-12-23T09:00:00+08:00",
          airline: "亞洲航空",
          airline_code: "AK",
        }],
        failed_dates: [],
      }),
    }),
  }), { hash: "#token=short-token" });
  await env.fire();
  assert.strictEqual(env.elements.source.value, "skyscanner");

  // Changing source is draft-only and blocks immediate query until applied.
  env.elements.source.value = "google";
  assert.strictEqual(calls.length, 2);
  env.elements.queryButton.click();
  await flush(10);
  assert.ok(!calls.some((call) => call.url === "/api/line-web/query"));
  assert.match(env.elements.toastError.textContent, /尚未套用/);
  env.runTimers();

  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.strictEqual(savedBodies[0].source, "google");
  assert.strictEqual(env.elements.source.value, "google");
  assert.strictEqual(env.elements.toastSuccess.textContent, "設定已套用。");
  env.runTimers();

  // Query result link/source line follow the offer source label.
  env.elements.queryButton.click();
  await flush(10);
  assert.strictEqual(env.elements.queryStatus.textContent, "共 1 筆結果");
  let text = "";
  let link = null;
  walk(env.elements.resultsList, (node) => {
    text += node.textContent || "";
    if (node.tagName === "A") link = node;
  });
  assert.ok(text.includes("來源：Skyscanner"));
  assert.ok(link);
  assert.strictEqual(link.textContent, "查看 Skyscanner");
  assert.strictEqual(
    link.href,
    "https://www.skyscanner.com.tw/transport/flights/tpe/fuk/261230/270106/"
  );

  // Invalid source is rejected client-side without calling PUT.
  env.elements.source.value = "kiwi";
  env.elements.applySettingsButton.click();
  await flush(10);
  assert.strictEqual(savedBodies.length, 1);
  assert.match(env.elements.toastError.textContent, /機票來源需為 Google Flights 或 Skyscanner/);
  env.runTimers();

  // Revert restores the saved server source.
  env.elements.source.value = "skyscanner";
  env.elements.revertSettingsButton.click();
  await flush(10);
  assert.strictEqual(env.elements.source.value, "google");
  console.log("OK");
})().catch((error) => { console.error(error); process.exit(1); });
""")


if __name__ == "__main__":
    unittest.main()
