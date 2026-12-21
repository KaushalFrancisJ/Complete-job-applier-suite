"""Central LangGraph sweep coordinator combining discovery, evaluation, auto-apply, and manual-apply."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from src.applier import UnifiedAutoApplier
from src.discovery.unified_discovery import DiscoveredJob, UnifiedDiscoveryEngine
from src.error_log import log_error
from src.graph.workflow import build_job_graph
from src.legacy_bridge import legacy_src_context
from src.observability import trace_span
from src.state.state_manager import JobRecord, StateManager, sort_records_priority

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[1]
JOB_APPLIER_DIR = ROOT_DIR / "job-applier-custom"


def load_config(config_path: Path = ROOT_DIR / "config.json") -> Dict[str, Any]:
    return json.loads(config_path.read_text(encoding="utf-8"))


def load_cv_text(config: Dict[str, Any]) -> str:
    cv_rel = config.get("candidate", {}).get("base_cv_md", "job-applier-custom/cv.md")
    cv_path = ROOT_DIR / cv_rel
    if cv_path.exists():
        return cv_path.read_text(encoding="utf-8")
    return ""


class UnifiedJobSuiteEngine:
    """Runs a full discovery -> LangGraph evaluation -> auto-apply / manual-audit sweep."""

    def __init__(self, config_path: Path = ROOT_DIR / "config.json") -> None:
        self.config = load_config(config_path)
        self.cv_text = load_cv_text(self.config)
        self.state_mgr = StateManager(
            state_path=ROOT_DIR / "state" / "applications.json",
            dashboard_data_path=ROOT_DIR / "dashboard" / "data.js",
        )
        self.discovery = UnifiedDiscoveryEngine(self.config)

    def _start_driver(self) -> Any:
        with legacy_src_context():
            from src.browser_driver import PlaywrightDriver  # type: ignore

            browser_cfg = self.config.get("browser", {})
            user_data_dir = (ROOT_DIR / browser_cfg.get("user_data_dir", "./job-applier-custom/browser_profile")).resolve()
            driver = PlaywrightDriver(
                user_data_dir=user_data_dir,
                headless=bool(browser_cfg.get("headless", False)),
            )
            driver.start()
            return driver

    def run_sweep(
        self,
        dry_run: bool = False,
        platform_filter: Optional[str] = None,
        max_jobs: int = 40,
    ) -> Dict[str, int]:
        if not dry_run:
            self.state_mgr.sync_from_remote()
        self.state_mgr.load()

        driver = None
        if not dry_run:
            try:
                driver = self._start_driver()
            except Exception as exc:
                logger.warning("Could not start Playwright driver (%s); continuing without browser.", exc)

        try:
            with trace_span(
                "run_sweep",
                {"dry_run": dry_run, "platform_filter": platform_filter or "all", "max_jobs": max_jobs},
            ) as sweep_span:
                with trace_span("discover_all", {"dry_run": dry_run, "platform_filter": platform_filter or "all"}) as disc_span:
                    jobs = self.discovery.discover_all(
                        driver=driver,
                        state_mgr=self.state_mgr,
                        dry_run=dry_run,
                        platform_filter=platform_filter,
                    )
                    if disc_span is not None:
                        disc_span.set_attribute("discovered_count", len(jobs))
                logger.info("Discovered %d new jobs.", len(jobs))

                applier = UnifiedAutoApplier(self.config, self.state_mgr, driver=driver)
                graph = build_job_graph(self.config, self.cv_text, applier_fn=applier.apply)

                # Phase 1: Prefilter + evaluate all discovered jobs first
                evaluated: list[tuple[DiscoveredJob, Dict[str, Any], str]] = []
                for job in jobs:
                    disc_ts = getattr(job, "discovered_at", "") or datetime.now(timezone.utc).isoformat()
                    init_state = {
                        "job_id": job.id,
                        "platform": job.platform,
                        "title": job.title,
                        "company": job.company,
                        "url": job.url,
                        "location": job.location,
                        "salary_lpa": job.salary_lpa,
                        "jd_text": job.jd_text,
                        "raw_ref": job.raw_ref,
                        "dry_run": dry_run,
                        "eval_only": True,
                    }
                    try:
                        eval_state = graph.invoke(init_state)
                    except Exception as exc:
                        log_error(
                            "sweep.evaluate",
                            f"Evaluation failed: {exc}",
                            job_id=job.id,
                            platform=job.platform,
                            title=job.title,
                            company=job.company,
                            url=job.url,
                            exc=exc,
                        )
                        continue
                    evaluated.append((job, eval_state, disc_ts))

                # Phase 2: Sort by highest match_score first, then newest discovered_at first
                evaluated.sort(
                    key=lambda item: (
                        int((item[1].get("evaluation") or {}).get("match_score", 0)),
                        item[2],
                    ),
                    reverse=True,
                )

                # Phase 3: Apply / tailor top-ranked jobs up to max_jobs
                processed = 0
                for job, eval_state, disc_ts in evaluated[:max_jobs]:
                    exec_state = dict(eval_state)
                    exec_state["eval_only"] = False
                    exec_state["skip_eval"] = True
                    with trace_span(
                        f"process_job:{job.platform}",
                        {
                            "job.id": job.id,
                            "job.platform": job.platform,
                            "job.title": job.title,
                            "job.company": job.company,
                            "job.url": job.url,
                        },
                    ) as job_span:
                        try:
                            final_state = graph.invoke(exec_state)
                        except Exception as exc:
                            log_error(
                                "sweep.process",
                                f"Pipeline execution failed: {exc}",
                                job_id=job.id,
                                platform=job.platform,
                                title=job.title,
                                company=job.company,
                                url=job.url,
                                exc=exc,
                            )
                            final_state = {
                                **exec_state,
                                "status": "ACTION_REQUIRED",
                                "notes": f"Pipeline error: {exc}",
                            }
                        eval_data = final_state.get("evaluation", {})
                        final_status = final_state.get("status", "FILTERED_OUT")
                        final_route = final_state.get("route", "skip")
                        final_notes = str(final_state.get("notes", ""))
                        if final_status == "ACTION_REQUIRED":
                            log_error(
                                "sweep.action_required",
                                final_notes or "Action required during job application",
                                job_id=job.id,
                                platform=job.platform,
                                title=job.title,
                                company=job.company,
                                url=job.url,
                            )
                        if job_span is not None:
                            job_span.set_attribute("job.status", final_status)
                            job_span.set_attribute("job.route", final_route)
                            job_span.set_attribute("job.match_score", int(eval_data.get("match_score", 0)))
                            if final_notes:
                                job_span.set_attribute("job.notes", final_notes[:500])
                        record = JobRecord(
                            id=job.id,
                            platform=job.platform,
                            title=job.title,
                            company=job.company,
                            url=job.url,
                            location=job.location,
                            salary_lpa=job.salary_lpa,
                            jd_text=job.jd_text[:4000],
                            status=final_status,
                            route=final_route,
                            match_score=int(eval_data.get("match_score", 0)),
                            archetype=str(eval_data.get("archetype", "")),
                            reasoning=str(eval_data.get("reasoning", "") or final_state.get("filter_reason", "")),
                            pitch_note=str(final_state.get("pitch_note", "")),
                            hiring_manager_audit=final_state.get("hiring_manager_audit", {}),
                            outreach_message=str(final_state.get("outreach_message", "")),
                            tailored_tex_path=str(final_state.get("tailored_tex_path", "")),
                            tailored_pdf_path=str(final_state.get("tailored_pdf_path", "")),
                            notes=final_notes,
                            portal_error=final_notes if final_status == "ACTION_REQUIRED" else "",
                            discovered_at=disc_ts,
                        )
                        self.state_mgr.upsert(record)
                        self.state_mgr.save(trigger_hooks=False)
                        processed += 1

                self._write_daily_report()
                self.state_mgr.save(trigger_hooks=True)
                counts = self.state_mgr.summary_counts()
                if sweep_span is not None:
                    sweep_span.set_attribute("processed_count", processed)
                logger.info("Sweep finished (%d processed). Counts: %s", processed, counts)
                return counts
        finally:
            if driver is not None:
                try:
                    driver.close()
                except Exception:
                    pass

    def _write_daily_report(self) -> None:
        reports_dir = ROOT_DIR / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now(timezone.utc).date().isoformat()
        report_path = reports_dir / f"daily_report_{today}.md"

        manual = sort_records_priority(self.state_mgr.get_by_status("MANUAL_QUEUE"))
        applied = self.state_mgr.get_by_status("APPLIED")
        lines = [
            f"# Unified Job Suite Report — {today}",
            "",
            f"- **Auto-Applied:** {len(applied)}",
            f"- **Manual-Apply Queue (Audited + Custom LaTeX PDF):** {len(manual)}",
            "",
            "## Manual-Apply Queue",
        ]
        for rec in manual:
            hm = rec.hiring_manager_audit or {}
            lines.append(
                f"- **[{rec.platform}] {rec.title}** @ {rec.company} "
                f"(Match: {rec.match_score}/100, HM: {hm.get('verdict', 'N/A')} {hm.get('audit_score', '-')}/5) "
                f"— [Job Link]({rec.url}) | PDF: `{rec.tailored_pdf_path}`"
            )
        report_path.write_text("\n".join(lines), encoding="utf-8")
