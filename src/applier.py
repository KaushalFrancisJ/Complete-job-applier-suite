"""Playwright auto-applier adapter reusing job-applier-custom platforms with bug fixes."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

from src.legacy_bridge import legacy_src_context
from src.state.state_manager import StateManager

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[1]


class UnifiedAutoApplier:
    """Wraps job-applier-custom platform handlers with daily limits, WAAS rolling quota, & LaTeX base PDF."""

    def __init__(self, config: Dict[str, Any], state_mgr: StateManager, driver: Any = None) -> None:
        self.config = config
        self.state_mgr = state_mgr
        self.driver = driver
        self.max_daily = int(
            config.get("watcher", {}).get("max_daily_applications_per_platform", 25)
        )
        self.base_pdf_path = (
            ROOT_DIR / config.get("candidate", {}).get("base_resume_pdf", "templates/resume_base.pdf")
        ).resolve()
        self._platforms: Dict[str, Any] = {}

    def _init_legacy(self) -> None:
        if self._platforms:
            return
        with legacy_src_context():
            from src.platforms.wellfound import WellfoundPlatform  # type: ignore
            from src.platforms.workatastartup import WorkAtAStartupPlatform  # type: ignore
            from src.platforms.instahyre import InstahyrePlatform  # type: ignore
            from src.platforms.cutshort import CutshortPlatform  # type: ignore
            from src.platforms.hirist import HiristPlatform  # type: ignore

            self._platforms = {
                "wellfound": WellfoundPlatform(config=self.config, driver=self.driver),
                "workatastartup": WorkAtAStartupPlatform(config=self.config, driver=self.driver),
                "instahyre": InstahyrePlatform(config=self.config, driver=self.driver),
                "cutshort": CutshortPlatform(config=self.config, driver=self.driver),
                "hirist": HiristPlatform(config=self.config, driver=self.driver),
            }

    def _today_count(self, platform: str) -> int:
        today = datetime.now(timezone.utc).date().isoformat()
        return sum(
            1
            for r in self.state_mgr.records.values()
            if r.platform.lower() == platform.lower()
            and r.status == "APPLIED"
            and r.updated_at.startswith(today)
        )

    def _waas_slots_available(self) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        used = 0
        for r in self.state_mgr.records.values():
            if r.platform.lower() == "workatastartup" and r.status == "APPLIED":
                try:
                    dt = datetime.fromisoformat(r.updated_at)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt >= cutoff:
                        used += 1
                except Exception:
                    pass
        return max(0, 5 - used)

    def apply(self, state: Dict[str, Any]) -> Dict[str, Any]:
        self._init_legacy()
        plat = (state.get("platform") or "").lower()
        handler = self._platforms.get(plat)
        if handler is None:
            return {"redirect_to_manual": True, "notes": f"Platform '{plat}' is manual-only."}

        if self._today_count(plat) >= self.max_daily:
            return {
                "status": "QUOTA_EXHAUSTED",
                "notes": f"Daily limit ({self.max_daily}) reached for {plat}.",
            }

        if plat == "workatastartup" and self._waas_slots_available() <= 0:
            return {
                "status": "QUOTA_EXHAUSTED",
                "notes": "WAAS 5-per-7-days rolling quota exhausted.",
            }

        if self.driver is None:
            return {"status": "ACTION_REQUIRED", "notes": "Playwright driver not initialized."}

        raw_job = state.get("raw_ref")
        if raw_job is None:
            with legacy_src_context():
                from src.platforms.base import RawJob  # type: ignore

                raw_job = RawJob(
                    platform=plat,
                    job_id=state["job_id"],
                    title=state["title"],
                    company=state["company"],
                    location=state.get("location", ""),
                    salary=str(state.get("salary_lpa") or "Competitive"),
                    description=state.get("jd_text", ""),
                    url=state["url"],
                )

        pitch = state.get("pitch_note", "")
        try:
            res = handler.apply_to_job(
                raw_job,
                pitch_note=pitch,
                resume_path=self.base_pdf_path,
            )
            if isinstance(res, tuple):
                ok, msg = bool(res[0]), str(res[1])
            else:
                ok, msg = bool(res), ""
        except Exception as exc:
            logger.exception("Auto-apply error on %s (%s): %s", plat, state.get("title"), exc)
            return {"status": "ACTION_REQUIRED", "notes": f"Apply exception: {exc}"}

        msg_u = (msg or "").upper()
        if "EXTERNAL" in msg_u or "REDIRECT" in msg_u or "ACTION_REQUIRED" in msg_u:
            return {
                "redirect_to_manual": True,
                "notes": f"External ATS / screening detected during {plat} apply: {msg}",
            }
        if "EXPIRED" in msg_u or "CLOSED" in msg_u:
            return {"status": "EXPIRED", "notes": msg}
        if ok:
            return {"status": "APPLIED", "notes": msg or f"Auto-applied via {plat}."}

        return {"status": "ACTION_REQUIRED", "notes": msg or "Auto-apply did not complete."}
