from __future__ import annotations

import asyncio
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
        self.catchup_started = asyncio.Event()
        self.catchup_release = asyncio.Event()
        self.catchup_release.set()

    async def maybe_run_missed_schedule(self) -> None:
        self.catchup_calls += 1
        self.catchup_started.set()
        await self.catchup_release.wait()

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
            assert scheduler._catchup_task is not None
            await asyncio.wait_for(scheduler._catchup_task, timeout=1)
            self.assertEqual(service.catchup_calls, 1)
            await scheduler.stop()
        self.assertTrue(fake_scheduler.stopped)

    async def test_start_does_not_wait_for_a_slow_catchup(self) -> None:
        settings = make_settings(Path("."))
        service = FakeService()
        service.catchup_release.clear()
        fake_scheduler = FakeScheduler()
        with patch("travelbot.scheduler.AsyncIOScheduler", return_value=fake_scheduler):
            scheduler = DailyScheduler(settings, service)  # type: ignore[arg-type]
            await scheduler.start()
            # start() must return even though maybe_run_missed_schedule is
            # blocked in the background.
            self.assertTrue(fake_scheduler.started)
            await asyncio.wait_for(service.catchup_started.wait(), timeout=1)
            self.assertFalse(scheduler._catchup_task.done())  # type: ignore[union-attr]
            service.catchup_release.set()
            assert scheduler._catchup_task is not None
            await asyncio.wait_for(scheduler._catchup_task, timeout=1)
            await scheduler.stop()


if __name__ == "__main__":
    unittest.main()
