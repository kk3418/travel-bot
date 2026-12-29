"""Playwright/raw-Chromium full-page fallback for Skyscanner.

Skyscanner protects its public site with HUMAN Security / PerimeterX.  When
the pure-HTTP session is blocked, this fallback launches the same raw
headless Chromium runtime used by the Google Flights transport (Playwright
``connect_over_cdp``, fresh context, ``--use-mock-keychain``), loads the
public search page and intercepts the page's own ``web-unified-search``
radar responses until one reports a complete search.
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import google_flights_browser as _browser_runtime
from .skyscanner_provider import (
    RADAR_SEARCH_PATH,
    SkyscannerPage,
    SkyscannerQuery,
    SkyscannerSourceError,
)

_CHALLENGE_URL_MARKER = "/sttc/px/captcha-v2/"
_CHALLENGE_TEXT_MARKERS = (
    "Are you a person or a robot",
    "Please don’t take this personally",
    "Please don't take this personally",
)


class SkyscannerBrowserError(SkyscannerSourceError):
    """The raw-browser fallback failed or was challenged."""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SkyscannerBrowserError("Skyscanner 瀏覽器 fallback 逾時。")
    return remaining


def _translate_browser_error(error: Exception) -> SkyscannerBrowserError:
    if isinstance(error, SkyscannerBrowserError):
        return error
    text = str(error).strip() or type(error).__name__
    lowered = text.casefold()
    if "timed out" in lowered or "timeout" in lowered or "逾時" in text:
        return SkyscannerBrowserError("Skyscanner 瀏覽器 fallback 逾時。")
    if (
        "executable doesn't exist" in lowered
        or "找不到可用的 chromium" in lowered
        or "找不到可用的瀏覽器執行檔" in text
        or "chromium 執行檔" in lowered
    ):
        return SkyscannerBrowserError(
            "找不到可用的 Chromium 執行檔；請執行 "
            "`python -m playwright install chromium` 或設定 "
            "TRAVEL_BOT_CHROME_PATH。"
        )
    if "找不到 playwright 套件" in lowered or "playwright 套件" in lowered:
        return SkyscannerBrowserError(
            "找不到 Playwright 套件；請執行 `pip install -e .` 後再執行 "
            "`python -m playwright install chromium`。"
        )
    safe = text.replace("Google Flights", "Skyscanner")
    return SkyscannerBrowserError(f"Skyscanner 瀏覽器 fallback 失敗：{safe}")


class _ResponseCollector:
    """Collect radar API JSON responses from Playwright response events."""

    def __init__(self) -> None:
        self.complete_payload: dict[str, Any] | None = None
        self.blocked = False
        self.failure: str | None = None

    def on_response(self, response: Any) -> None:
        try:
            url = str(getattr(response, "url", "") or "")
            if RADAR_SEARCH_PATH not in url:
                return
            status = getattr(response, "status", None)
            if status == 403:
                self._classify_blocked_response(response)
                return
            if status != 200:
                if self.failure is None:
                    self.failure = (
                        f"Skyscanner fallback API returned HTTP {status}."
                    )
                return
            try:
                text = response.text()
            except Exception:
                if self.failure is None:
                    self.failure = (
                        "Skyscanner fallback API response could not be read."
                    )
                return
            if not isinstance(text, str) or not text:
                if self.failure is None:
                    self.failure = (
                        "Skyscanner fallback API returned an empty response."
                    )
                return
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                if self.failure is None:
                    self.failure = (
                        "Skyscanner fallback API returned malformed JSON."
                    )
                return
            if not isinstance(payload, dict):
                if self.failure is None:
                    self.failure = (
                        "Skyscanner fallback API response has an unexpected shape."
                    )
                return
            if self._is_blocked_payload(payload):
                self.blocked = True
                return
            context = payload.get("context")
            itineraries = payload.get("itineraries")
            if (
                isinstance(context, dict)
                and context.get("status") == "complete"
                and isinstance(itineraries, dict)
                and isinstance(itineraries.get("results"), list)
            ):
                self.complete_payload = payload
        except Exception:
            if self.failure is None:
                self.failure = "Skyscanner fallback response handling failed."

    @staticmethod
    def _is_blocked_payload(payload: dict[str, Any]) -> bool:
        if payload.get("reason") == "blocked":
            return True
        redirect = payload.get("redirect_to")
        if isinstance(redirect, str) and _CHALLENGE_URL_MARKER in redirect:
            return True
        return "captcha" in json.dumps(payload, ensure_ascii=False).lower() and (
            payload.get("reason") in {"blocked", "captcha"}
        )

    def _classify_blocked_response(self, response: Any) -> None:
        try:
            text = response.text()
        except Exception:
            text = ""
        if (
            _CHALLENGE_URL_MARKER in text
            or '"blocked"' in text
            or "captcha" in text.lower()
        ):
            self.blocked = True
        elif self.failure is None:
            self.failure = "Skyscanner fallback API returned HTTP 403."


def _page_is_challenge(page: Any) -> bool:
    try:
        info = page.evaluate(
            """() => ({
                url: location.href || "",
                title: document.title || "",
                text: document.body ? document.body.innerText.slice(0, 500) : ""
            })"""
        )
    except Exception:
        return False
    if not isinstance(info, dict):
        return False
    url = str(info.get("url", ""))
    if _CHALLENGE_URL_MARKER in url:
        return True
    text = str(info.get("text", ""))
    return any(marker in text for marker in _CHALLENGE_TEXT_MARKERS)


def _wait_for_complete(
    page: Any,
    collector: _ResponseCollector,
    *,
    deadline: float,
) -> SkyscannerPage:
    while True:
        if collector.complete_payload is not None:
            return SkyscannerPage(payload=collector.complete_payload)
        if collector.blocked:
            raise SkyscannerBrowserError(
                "Skyscanner 被反爬驗證擋下（captcha），無法完成瀏覽器 fallback。"
            )
        if _page_is_challenge(page):
            raise SkyscannerBrowserError(
                "Skyscanner 被反爬驗證擋下（captcha），無法完成瀏覽器 fallback。"
            )
        if collector.failure is not None:
            raise SkyscannerBrowserError(collector.failure)
        remaining = _remaining(deadline)
        if remaining <= 0.01:
            raise SkyscannerBrowserError("Skyscanner 瀏覽器 fallback 逾時。")
        try:
            page.wait_for_timeout(max(1, int(min(0.25, remaining) * 1000)))
        except Exception as error:
            raise _translate_browser_error(error) from error


def _collect_with_page(
    page: Any,
    query: SkyscannerQuery,
    *,
    deadline: float,
) -> SkyscannerPage:
    collector = _ResponseCollector()
    page.on("response", collector.on_response)
    remaining_ms = max(1000, int(_remaining(deadline) * 1000))
    try:
        page.goto(query.url(), wait_until="domcontentloaded", timeout=remaining_ms)
    except Exception as error:
        raise _translate_browser_error(error) from error
    return _wait_for_complete(page, collector, deadline=deadline)


def fetch_page_with_browser(
    query: SkyscannerQuery,
    *,
    timeout_seconds: float = 30.0,
    browser_path: str | None = None,
) -> SkyscannerPage:
    """Load Skyscanner in the raw headless browser and capture radar results."""
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    context: Any = None
    try:
        executable = _browser_runtime.find_chrome_executable(browser_path)
        with _browser_runtime._raw_browser_session(
            executable, deadline=deadline
        ) as browser:
            try:
                context = browser.new_context(
                    locale="zh-TW",
                    timezone_id="Asia/Taipei",
                    viewport={"width": 1280, "height": 1600},
                )
                page = context.new_page()
                remaining_ms = max(1000, int(_remaining(deadline) * 1000))
                page.set_default_timeout(remaining_ms)
                cdp = context.new_cdp_session(page)
                cdp.send("Network.enable")
                user_agent = _browser_runtime._desktop_user_agent(
                    getattr(browser, "version", "")
                )
                cdp.send(
                    "Network.setUserAgentOverride",
                    {
                        "userAgent": user_agent,
                        "acceptLanguage": "zh-TW,zh;q=0.9,en;q=0.8",
                    },
                )
                try:
                    cdp.send(
                        "Emulation.setLocaleOverride", {"locale": "zh-TW"}
                    )
                except Exception:
                    pass
                return _collect_with_page(page, query, deadline=deadline)
            except Exception as error:
                raise _translate_browser_error(error) from error
    except Exception as error:
        raise _translate_browser_error(error) from error
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass


__all__ = [
    "SkyscannerBrowserError",
    "_ResponseCollector",
    "fetch_page_with_browser",
]
