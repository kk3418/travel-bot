"""Single-source validation patterns for user/API-supplied codes and times.

Leaf module: ``config``, ``criteria``, ``store`` and the web layer all
import these patterns, so this module must not import any of them. The
settings web app mirrors the same rules client-side
(``travelbot/web/logic.js``); tests/test_web_contract.py locks the two
sides to behaviorally equivalent samples instead of duplicating values.
"""

from __future__ import annotations

import re

AIRPORT_PATTERN = re.compile(r"^[A-Z]{3}$")
AIRLINE_PATTERN = re.compile(r"^[A-Z0-9]{2}$")
DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# Strict HH:MM (24-hour, two-digit) time for the daily-push setting
# persisted by the settings web API and claimed by the scheduler.
NOTIFY_TIME_PATTERN = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
