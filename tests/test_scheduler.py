from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import make_settings
from travelbot.scheduler import DailyScheduler


class FakeScheduler:
    def __init__(self, **kwargs) -> None:
        self.jobs = []
        self.started = False
        self.stopped = False

    def add_job(self, function, **kwargs) -> None:
        self.jobs.append((function, kwargs))

    def start(self) -> None:
        self.started = True

    def shutdown(self, wait: bool = False) -> None:
        self.stopped = True


class FakeService:
    def __init__(self) -> None:
        self.catchup_calls = 0

    async def maybe_run_missed_schedule(self) -> None:
        self.catchup_calls += 1

    async def run_daily_search(self) -> None:
        pass


class DailySchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_registers_daily_and_catchup_jobs_and_stops(self) -> None:
        settings = make_settings(Path("."))
        service = FakeService()
        fake_scheduler = FakeScheduler()
        with patch("travelbot.scheduler.AsyncIOScheduler", return_value=fake_scheduler):
            scheduler = DailyScheduler(settings, service)  # type: ignore[arg-type]
            await scheduler.start()
            self.assertTrue(fake_scheduler.started)
            self.assertEqual(len(fake_scheduler.jobs), 2)
            self.assertEqual(service.catchup_calls, 1)
            await scheduler.stop()
        self.assertTrue(fake_scheduler.stopped)


if __name__ == "__main__":
    unittest.main()
