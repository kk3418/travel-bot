from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_JS = ROOT / "travelbot" / "web" / "settings.js"
LOGIC_JS = ROOT / "travelbot" / "web" / "logic.js"


class WebSettingsJsTests(unittest.TestCase):
    """Node DOM-stub checks for settings.js bootstrap/save/query edge cases."""

    def _run(self, script: str) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is required for JS settings tests")
        result = subprocess.run(
            [node, "-e", script, str(SETTINGS_JS), str(LOGIC_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_bootstrap_validation_and_save_before_query(self) -> None:
        self._run(r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const logicCode = fs.readFileSync(process.argv[2], "utf8");

function makeElement(id) {
  return {
    id,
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
    children: [],
    listeners: {},
    attrs: {},
    addEventListener(type, fn) {
      (this.listeners[type] ||= []).push(fn);
    },
    setAttribute(key, value) { this.attrs[key] = value; },
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren() { this.children = []; },
    focus() {},
    click() { (this.listeners.click || []).forEach((fn) => fn({})); },
  };
}

function settingsData(overrides) {
  return Object.assign({
    origin: "TPE",
    destination: "FUK",
    date_start: "2026-12-24",
    date_end: "2026-12-31",
    airlines: ["BR", "CI", "CX", "IT", "JL", "JX"],
    notify: { enabled: false, time: null },
    today: "2026-12-23",
    date_bounds: {
      start_min: "2026-12-23",
      start_max: "2027-06-21",
      return_max_offset_days: 30,
    },
    airports: [
      { code: "FUK", zh: "福岡機場", en: "Fukuoka Airport" },
      { code: "TPE", zh: "桃園國際機場", en: "Taoyuan International Airport" },
    ],
    airlines_catalog: [
      { code: "CI", zh: "中華航空", en: "China Airlines" },
      { code: "BR", zh: "長榮航空", en: "EVA Air" },
      { code: "U2", zh: null, en: "easyJet" },
    ],
  }, overrides || {});
}

async function flush(ms) {
  await new Promise((resolve) => setTimeout(resolve, ms || 0));
}

function makeEnv(fetchImpl, options) {
  const opts = options || {};
  const ids = [
    "bootStatus", "app", "authError", "authErrorMessage", "routeSummary", "errorBanner",
    "statusBanner", "destinationCombo", "destinationInput", "destinationApply",
    "destinationList", "startDate", "endDate", "airlineList", "addAirlineInput",
    "addAirlineButton", "resetAirlinesButton", "resetSettingsButton",
    "notifyEnabled", "notifyTime", "queryButton", "queryStatus", "resultsList",
  ];
  const elements = {};
  ids.forEach((id) => { elements[id] = makeElement(id); });
  const docListeners = {};
  const document = {
    getElementById(id) { return elements[id] || makeElement(id); },
    addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
    createElement(tag) { return makeElement(tag); },
  };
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
  const window = {
    localStorage: storage,
    location,
    history: {
      replaceState() {
        historyCalls.push(Array.from(arguments));
        location.hash = "";
      },
    },
  };
  const context = {
    window,
    document,
    fetch: fetchImpl,
    URL,
    URLSearchParams,
    console,
    setTimeout,
    Promise,
    navigator: {},
  };
  context.globalThis = context;
  vm.createContext(context);
  vm.runInContext(logicCode, context);
  vm.runInContext("window.TravelBotLogic = TravelBotLogic;", context);
  vm.runInContext(code, context);
  async function fire() {
    const fns = docListeners.DOMContentLoaded || [];
    await Promise.all(fns.map((fn) => fn()));
    await flush(0);
  }
  return { elements, window, historyCalls, storage, fire };
}

(async () => {
  // 1) Network failure during exchange keeps the short-token fragment and shows a retryable error.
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

  // 2) Successful bootstrap: exchange clears hash, stores long token, renders settings.
  // 3) Invalid destination input is reverted to the current effective destination.
  // 4) A pending date save settles before "立即查詢" sends the query request.
  {
    const calls = [];
    let resolveSave;
    const saveResponse = new Promise((resolve) => { resolveSave = resolve; });
    const fetchImpl = async (url, init) => {
      const method = (init && init.method) || "GET";
      calls.push({ url, method, headers: (init && init.headers) || {} });
      if (url === "/api/line-web/token/exchange") {
        return { ok: true, status: 200, json: async () => ({ token: "long-token" }) };
      }
      if (url === "/api/line-web/settings" && method === "GET") {
        return { ok: true, status: 200, json: async () => settingsData() };
      }
      if (url === "/api/line-web/settings/dates") {
        return saveResponse.then(() => ({
          ok: true,
          status: 200,
          json: async () => settingsData({ date_start: "2026-12-25" }),
        }));
      }
      if (url === "/api/line-web/query") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            status: "no_results",
            offers: [],
            failed_dates: [],
            message: "查無符合條件的機票。",
          }),
        };
      }
      throw new Error("unexpected request " + method + " " + url);
    };
    const env = makeEnv(fetchImpl, { hash: "#token=short-token" });
    await env.fire();
    assert.strictEqual(env.historyCalls.length, 1);
    assert.strictEqual(env.window.location.hash, "");
    assert.strictEqual(
      env.storage.getItem("travelbot.lineWeb.longToken"),
      "long-token"
    );
    assert.strictEqual(env.elements.app.hidden, false);
    assert.strictEqual(env.elements.bootStatus.hidden, true);
    assert.strictEqual(env.elements.destinationInput.value, "FUK");
    assert.ok(
      calls.every(
        (call) => call.headers["ngrok-skip-browser-warning"] === "1"
      ),
      "every settings request must bypass the ngrok browser warning"
    );

    env.elements.destinationInput.value = "XX";
    env.elements.destinationApply.click();
    assert.match(env.elements.errorBanner.textContent, /目的地需為 3 碼/);
    assert.strictEqual(env.elements.destinationInput.value, "FUK");

    env.elements.startDate.value = "2026-12-25";
    (env.elements.startDate.listeners.change || []).forEach((fn) => fn({}));
    await flush(0);
    assert.ok(calls.some((call) => call.url === "/api/line-web/settings/dates"));
    env.elements.queryButton.click();
    await flush(0);
    assert.strictEqual(
      calls.filter((call) => call.url === "/api/line-web/query").length,
      0,
      "query must wait for the pending date save"
    );
    resolveSave();
    await flush(10);
    const queryIndex = calls.findIndex((call) => call.url === "/api/line-web/query");
    const saveIndex = calls.findIndex((call) => call.url === "/api/line-web/settings/dates");
    assert.ok(saveIndex >= 0 && queryIndex > saveIndex);
    assert.strictEqual(env.elements.queryStatus.textContent, "查無符合條件的機票。");
    assert.strictEqual(env.elements.queryButton.disabled, false);
  }
  console.log("OK");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
""")


if __name__ == "__main__":
    unittest.main()
