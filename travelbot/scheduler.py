from __future__ import annotations

import asyncio
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .config import Settings
from .service import TravelBotService

logger = logging.getLogger(__name__)


class DailyScheduler:
    def __init__(self, settings: Settings, service: TravelBotService) -> None:
        self.settings = settings
        self.service = service
        self._scheduler = AsyncIOScheduler(timezone=settings.timezone)
        self._started = False
        self._catchup_task: asyncio.Task[object] | None = None

    async def start(self) -> None:
        if self._started:
            return
        self._scheduler.add_job(
            self.service.run_daily_search,
            trigger=CronTrigger(
                hour=self.settings.daily_at.hour,
                minute=self.settings.daily_at.minute,
                timezone=self.settings.timezone,
            ),
            id="daily-flight-search",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
        # A periodic check catches up once after the host wakes or the app starts
        # after today's scheduled time. SQLite prevents duplicate daily attempts.
        self._scheduler.add_job(
            self.service.maybe_run_missed_schedule,
            trigger=IntervalTrigger(seconds=30),
            id="missed-flight-search-check",
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()
        self._started = True
        # The catch-up may run a full travel-window Google search. Never block
        # the uvicorn lifespan (and therefore /health and /webhook) on it.
        self._catchup_task = asyncio.create_task(
            self.service.maybe_run_missed_schedule()
        )
        self._catchup_task.add_done_callback(self._log_catchup_failure)
        logger.info(
            "Daily scheduler started for %s at %s",
            self.settings.timezone.key,
            self.settings.daily_at.strftime("%H:%M"),
        )

    @staticmethod
    def _log_catchup_failure(task: asyncio.Task[object]) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception("Missed-schedule catch-up failed.")

    async def stop(self) -> None:
        if not self._started:
            return
        if self._catchup_task is not None and not self._catchup_task.done():
            self._catchup_task.cancel()
            await asyncio.gather(self._catchup_task, return_exceptions=True)
        self._catchup_task = None
        self._scheduler.shutdown(wait=False)
        self._started = False
