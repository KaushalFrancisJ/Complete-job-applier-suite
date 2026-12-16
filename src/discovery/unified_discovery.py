"""Unified discovery: job-applier-custom portals + career-ops company career-page ATS scanners."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from src.legacy_bridge import import_legacy, legacy_src_context
from src.state.state_manager import StateManager, generate_job_id

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
JOB_APPLIER_DIR = ROOT_DIR / "job-applier-custom"
CAREER_OPS_DIR = ROOT_DIR / "career-ops"


@dataclass
class DiscoveredJob:
    id: str
    platform: str
    title: str
    company: str
    url: str
    location: str = ""
    salary_lpa: Optional[float] = None
    jd_text: str = ""
    raw_ref: Any = None


def _ensure_job_applier_on_path() -> None:
    p = str(JOB_APPLIER_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)


def _parse_career_ops_pipeline(pipeline_path: Path) -> List[DiscoveredJob]:
    """Parse career-ops/data/pipeline.md pending checklist or markdown table rows into DiscoveredJob entries."""
    if not pipeline_path.exists():
        return []

    jobs: List[DiscoveredJob] = []
    text = pipeline_path.read_text(encoding="utf-8", errors="replace")
    in_processed_section = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("## "):
            in_processed_section = line.lower().startswith("## processed")
            continue
        if in_processed_section:
            continue

        url = ""
        company = ""
        title = "Software Engineer"
        location = ""

        # Checklist format: - [ ] https://... | Company | Title | Location | posted: ...
        if line.startswith("- [ ] "):
            parts = [p.strip() for p in line[6:].split("|")]
            if not parts:
                continue
            m_link = re.search(r"\[[^\]]*\]\((https?://[^)]+)\)", parts[0])
            if m_link:
                url = m_link.group(1)
            else:
                m_raw = re.search(r"(https?://\S+)", parts[0])
                if m_raw:
                    url = m_raw.group(1).rstrip(")")
            if not url:
                continue
            company = parts[1] if len(parts) > 1 else ""
            title = parts[2] if len(parts) > 2 else "Software Engineer"
            location = parts[3] if len(parts) > 3 else ""
        # Standard markdown table rows: | Company | Role | Location | URL | ... |
        elif line.startswith("|") and not line.startswith("|---") and "| company" not in line.lower():
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) < 3:
                continue
            for cell in cells:
                m_link = re.search(r"\[[^\]]*\]\((https?://[^)]+)\)", cell)
                if m_link:
                    url = m_link.group(1)
                    break
                m_raw = re.search(r"(https?://\S+)", cell)
                if m_raw:
                    url = m_raw.group(1).rstrip(")")
                    break
            if not url:
                continue
            company = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cells[0]).strip()
            title = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cells[1]).strip() if len(cells) > 1 else "Software Engineer"
            location = cells[2].strip() if len(cells) > 2 else ""
        else:
            continue

        platform = "career_page"
        url_l = url.lower()
        for ats in ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "bamboohr", "teamtailor"):
            if ats in url_l:
                platform = ats
                break

        job_id = generate_job_id(platform, title, company, url)
        jobs.append(
            DiscoveredJob(
                id=job_id,
                platform=platform,
                title=title,
                company=company,
                url=url,
                location=location,
                jd_text="",
            )
        )
    return jobs


def _fetch_career_page_jd(url: str, timeout: int = 12) -> str:
    """Lightweight HTTP fetch + HTML text strip for career-page postings without a JD."""
    try:
        resp = httpx.get(
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        )
        if resp.status_code >= 400:
            return ""
        html = resp.text
        # Strip scripts/styles and tags
        html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"\s+", " ", text).strip()
        return text[:6000]
    except Exception:
        return ""


class UnifiedDiscoveryEngine:
    """Discovers jobs from job-applier-custom portals AND career-ops ATS/career-page scanners."""

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = config
        self.watcher_cfg = config.get("watcher", {})
        self.enabled_platforms = set(
            p.lower() for p in self.watcher_cfg.get("platforms_enabled", [])
        )

    def run_career_ops_scan(self, dry_run: bool = False) -> List[DiscoveredJob]:
        """Run `node scan.mjs --quiet` in career-ops and parse data/pipeline.md."""
        disc_cfg = self.watcher_cfg.get("discovery", {})
        if not disc_cfg.get("enable_career_ops_scanners", True):
            return []
        if not (CAREER_OPS_DIR / "scan.mjs").exists():
            return []

        timeout_sec = int(disc_cfg.get("career_ops_scan_timeout_sec", 120))
        if not dry_run:
            cmd = ["node", "scan.mjs", "--quiet"]
            try:
                res = subprocess.run(
                    cmd,
                    cwd=str(CAREER_OPS_DIR),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                    check=False,
                )
                if res.returncode != 0:
                    err_msg = (res.stderr or res.stdout or "").strip()
                    logger.warning(
                        "career-ops scan.mjs exited with code %d: %s",
                        res.returncode,
                        err_msg[:300],
                    )
            except Exception as exc:
                logger.warning("career-ops scan.mjs failed or timed out: %s", exc)

        jobs = _parse_career_ops_pipeline(CAREER_OPS_DIR / "data" / "pipeline.md")
        # Fetch JD text for up to 15 newly discovered career-page jobs so evaluator has context
        for job in jobs[:15]:
            if not job.jd_text and job.url:
                job.jd_text = _fetch_career_page_jd(job.url)
        return jobs

    def discover_portal_jobs(
        self,
        driver: Any,
        state_mgr: StateManager,
        dry_run: bool = False,
        platform_filter: Optional[str] = None,
    ) -> List[DiscoveredJob]:
        """Use job-applier-custom's Playwright scrapers + seed jobs, normalized to unified IDs."""
        with legacy_src_context():
            from src.discovery import JobDiscoveryEngine  # type: ignore

            legacy_engine = JobDiscoveryEngine(config=self.config, state_mgr=state_mgr)
            raw_jobs = legacy_engine.fetch_live_job_opportunities(
                driver=driver if not dry_run else None,
                state_mgr=state_mgr,
            )

        normalized: List[DiscoveredJob] = []
        for rj in raw_jobs:
            plat = (rj.platform or "").strip().lower()
            # Drop Naukri stub per user decision
            if plat == "naukri":
                continue
            if platform_filter and plat != platform_filter.lower():
                continue
            if self.enabled_platforms and plat not in self.enabled_platforms:
                continue

            uid = generate_job_id(plat, rj.title, rj.company, rj.url)
            if state_mgr.is_known(uid, rj.url):
                continue

            normalized.append(
                DiscoveredJob(
                    id=uid,
                    platform=plat,
                    title=rj.title,
                    company=rj.company,
                    url=rj.url,
                    location=getattr(rj, "location", "") or "",
                    salary_lpa=getattr(rj, "salary_lpa", None),
                    jd_text=getattr(rj, "description", "") or getattr(rj, "jd_text", "") or "",
                    raw_ref=rj,
                )
            )
        return normalized

    def discover_all(
        self,
        driver: Any,
        state_mgr: StateManager,
        dry_run: bool = False,
        platform_filter: Optional[str] = None,
    ) -> List[DiscoveredJob]:
        """Collect, filter, and deduplicate jobs across all portals and career pages."""
        all_jobs = self.discover_portal_jobs(
            driver=driver,
            state_mgr=state_mgr,
            dry_run=dry_run,
            platform_filter=platform_filter,
        )

        if not platform_filter or platform_filter.lower() in ("career_page", "ats"):
            if not self.enabled_platforms or "career_page" in self.enabled_platforms:
                career_jobs = self.run_career_ops_scan(dry_run=dry_run)
                for cj in career_jobs:
                    if not state_mgr.is_known(cj.id, cj.url):
                        all_jobs.append(cj)

        # Deduplicate within current batch
        seen: set[str] = set()
        unique: List[DiscoveredJob] = []
        for job in all_jobs:
            if job.id not in seen:
                seen.add(job.id)
                unique.append(job)
        return unique
