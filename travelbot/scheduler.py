from __future__ import annotations

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import Settings
from .service import TravelBotService

logger = logging.getLogger(__name__)


class DailyScheduler:
    """Run the lightweight per-minute due-notify tick."""

    def __init__(self, settings: Settings, service: TravelBotService) -> None:
        self.settings = settings
        self.service = service
        self._scheduler = AsyncIOScheduler(timezone=settings.timezone)
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._scheduler.add_job(
            self.service.tick_due_notifications,
            trigger=CronTrigger(
                minute="*",
                second=0,
                timezone=self.settings.timezone,
            ),
            id="notify-due-tick",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=30,
        )
        self._scheduler.start()
        self._started = True
        logger.info(
            "Daily notify scheduler started for %s (per-minute due check)",
            self.settings.timezone.key,
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._scheduler.shutdown(wait=False)
        self._started = False
