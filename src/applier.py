"""Playwright auto-applier adapter reusing job-applier-custom platforms with bug fixes."""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from src.legacy_bridge import legacy_src_context
from src.state.state_manager import StateManager

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[1]
JOB_APPLIER_DIR = ROOT_DIR / "job-applier-custom"


def _ensure_legacy_path() -> None:
    p = str(JOB_APPLIER_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)


class UnifiedAutoApplier:
    """Wraps job-applier-custom PlaywrightDriver & platform handlers with daily limits & LaTeX base PDF."""

    def __init__(self, config: Dict[str, Any], state_mgr: StateManager, driver: Any = None) -> None:
        self.config = config
        self.state_mgr = state_mgr
        self.driver = driver
        self.max_daily = int(
            config.get("watcher", {}).get("max_daily_applications_per_platform", 25)
        )
        self.base_pdf_path = str(
            (ROOT_DIR / config.get("candidate", {}).get("base_resume_pdf", "templates/resume_base.pdf")).resolve()
        )
        self._quota_mgr = None
        self._platforms: Dict[str, Any] = {}

    def _init_legacy(self) -> None:
        if self._platforms:
            return
        with legacy_src_context():
            from src.quota_manager import PlatformQuotaManager  # type: ignore
            from src.platforms.wellfound import WellfoundPlatform  # type: ignore
            from src.platforms.workatastartup import WorkAtAStartupPlatform  # type: ignore
            from src.platforms.instahyre import InstahyrePlatform  # type: ignore
            from src.platforms.cutshort import CutshortPlatform  # type: ignore
            from src.platforms.hirist import HiristPlatform  # type: ignore

            self._quota_mgr = PlatformQuotaManager(state_dir=str(JOB_APPLIER_DIR / "state"))
            self._platforms = {
                "wellfound": WellfoundPlatform(),
                "workatastartup": WorkAtAStartupPlatform(),
                "instahyre": InstahyrePlatform(),
                "cutshort": CutshortPlatform(),
                "hirist": HiristPlatform(),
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

        if plat == "workatastartup" and self._quota_mgr is not None:
            if not self._quota_mgr.can_apply("workatastartup"):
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
                id=state["job_id"],
                platform=plat,
                title=state["title"],
                company=state["company"],
                url=state["url"],
                location=state.get("location", ""),
                salary_lpa=state.get("salary_lpa"),
                jd_text=state.get("jd_text", ""),
            )

        pitch = state.get("pitch_note", "")
        try:
            ok, msg = handler.apply_to_job(
                raw_job,
                pitch=pitch,
                driver=self.driver,
                resume_path=self.base_pdf_path,
            )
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
            if plat == "workatastartup" and self._quota_mgr is not None:
                self._quota_mgr.record_application("workatastartup")
            return {"status": "APPLIED", "notes": msg or f"Auto-applied via {plat}."}

        return {"status": "ACTION_REQUIRED", "notes": msg or "Auto-apply did not complete."}
