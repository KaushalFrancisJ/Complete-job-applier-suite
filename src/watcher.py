"""Continuous watcher daemon with active-hours enforcement (fixes job-applier-custom bug)."""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from src.engine import UnifiedJobSuiteEngine

logger = logging.getLogger(__name__)


class UnifiedWatcherDaemon:
    """Polls on a jittered interval during configured active_hours."""

    def __init__(self, engine: UnifiedJobSuiteEngine) -> None:
        self.engine = engine
        self.watcher_cfg = engine.config.get("watcher", {})

    def is_within_active_window(self, now: Optional[datetime] = None) -> bool:
        ah = self.watcher_cfg.get("active_hours", {})
        tz_name = ah.get("timezone", "Asia/Kolkata")
        start_str = ah.get("start", "09:00")
        end_str = ah.get("end", "19:00")

        tz = ZoneInfo(tz_name)
        current = now.astimezone(tz) if now else datetime.now(tz)
        sh, sm = (int(x) for x in start_str.split(":"))
        eh, em = (int(x) for x in end_str.split(":"))

        start_mins = sh * 60 + sm
        end_mins = eh * 60 + em
        cur_mins = current.hour * 60 + current.minute
        return start_mins <= cur_mins <= end_mins

    def start_loop(self, dry_run: bool = False, platform_filter: Optional[str] = None) -> None:
        interval = int(self.watcher_cfg.get("interval_minutes", 10))
        jitter = int(self.watcher_cfg.get("jitter_minutes", 2))

        logger.info("Starting Unified Watcher Daemon (interval=%dm +/- %dm)...", interval, jitter)
        while True:
            if not self.is_within_active_window():
                logger.info("Outside active_hours window. Sleeping 5 minutes...")
                time.sleep(300)
                continue

            try:
                self.engine.run_sweep(dry_run=dry_run, platform_filter=platform_filter)
            except Exception as exc:
                logger.exception("Sweep error: %s", exc)

            sleep_secs = max(60, (interval * 60) + random.randint(-jitter * 60, jitter * 60))
            logger.info("Sleeping %d seconds until next sweep...", sleep_secs)
            time.sleep(sleep_secs)
