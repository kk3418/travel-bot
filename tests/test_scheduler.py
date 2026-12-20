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
        self.kwargs = kwargs

    def add_job(self, function, **kwargs) -> None:
        self.jobs.append((function, kwargs))

    def start(self) -> None:
        self.started = True

    def shutdown(self, wait: bool = False) -> None:
        self.stopped = True


class FakeService:
    def __init__(self) -> None:
        self.tick_calls = 0

    async def tick_due_notifications(self) -> None:
        self.tick_calls += 1


class DailySchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_registers_one_per_minute_tick_job_and_stops(self) -> None:
        settings = make_settings(Path("."))
        service = FakeService()
        fake_scheduler = FakeScheduler()
        with patch(
            "travelbot.scheduler.AsyncIOScheduler", return_value=fake_scheduler
        ):
            scheduler = DailyScheduler(settings, service)  # type: ignore[arg-type]
            await scheduler.start()
            self.assertTrue(fake_scheduler.started)
            self.assertEqual(len(fake_scheduler.jobs), 1)
            function, kwargs = fake_scheduler.jobs[0]
            self.assertEqual(function, service.tick_due_notifications)
            self.assertEqual(kwargs["id"], "notify-due-tick")
            self.assertEqual(kwargs["max_instances"], 1)
            self.assertTrue(kwargs["coalesce"])
            trigger = kwargs["trigger"]
            self.assertEqual(str(trigger), "cron[minute='*', second='0']")
            self.assertEqual(str(trigger.timezone), "Asia/Taipei")
            self.assertFalse(hasattr(scheduler, "_catchup_task"))
            await scheduler.stop()
        self.assertTrue(fake_scheduler.stopped)

    async def test_does_not_call_service_at_startup(self) -> None:
        settings = make_settings(Path("."))
        service = FakeService()
        fake_scheduler = FakeScheduler()
        with patch(
            "travelbot.scheduler.AsyncIOScheduler", return_value=fake_scheduler
        ):
            scheduler = DailyScheduler(settings, service)  # type: ignore[arg-type]
            await scheduler.start()
            self.assertEqual(service.tick_calls, 0)
            await scheduler.stop()


if __name__ == "__main__":
    unittest.main()
