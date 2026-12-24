"""Unit tests for the unified Complete Job Applier Suite."""

import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src.engine import load_config, load_cv_text
from src.error_log import log_error, read_error_logs
from src.graph.workflow import _deterministic_prefilter, build_job_graph
from src.llm.schemas import TailoredResumeContent
from src.resume.latex_builder import fact_check_tailored_content, get_pdf_page_count
from src.state.state_manager import JobRecord, generate_job_id, sort_records_priority
from src.watcher import UnifiedWatcherDaemon


class TestUnifiedSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(Path("config.json"))
        self.cv_text = load_cv_text(self.config)

    def test_base_latex_pdf_is_one_page(self) -> None:
        pdf = Path("templates/resume_base.pdf")
        self.assertTrue(pdf.exists())
        self.assertEqual(get_pdf_page_count(pdf), 1)

    def test_generate_job_id_deterministic(self) -> None:
        id1 = generate_job_id("LinkedIn", "AI Engineer", "Acme", "https://linkedin.com/jobs/123?trk=abc")
        id2 = generate_job_id("linkedin", " ai engineer ", "acme", "https://linkedin.com/jobs/123/")
        self.assertEqual(id1, id2)

    def test_fact_checker_blocks_fabricated_metrics(self) -> None:
        bad = TailoredResumeContent(
            skills_rows=[("AI", "RAG, PgVector")],
            experience_bullets=["Improved latency by 99% across 50M users."],
            selected_projects=[],
        )
        res_bad = fact_check_tailored_content(bad, self.cv_text)
        self.assertFalse(res_bad.passed)
        self.assertTrue(any("99%" in v for v in res_bad.violations))

        good = TailoredResumeContent(
            skills_rows=[("AI", "RAG, PgVector")],
            experience_bullets=["Improved RAG chatbot response accuracy by 40% in production."],
            selected_projects=[],
        )
        res_good = fact_check_tailored_content(good, self.cv_text)
        self.assertTrue(res_good.passed)

    def test_langgraph_routes_manual_vs_auto(self) -> None:
        graph = build_job_graph(self.config, self.cv_text, applier_fn=None)
        manual_res = graph.invoke(
            {
                "job_id": "test123",
                "platform": "linkedin",
                "title": "AI Engineer",
                "company": "TestCorp",
                "url": "https://linkedin.com/jobs/view/123",
                "location": "Bangalore, India",
                "jd_text": "Looking for Python, FastAPI, RAG, PgVector engineer.",
                "dry_run": True,
            }
        )
        self.assertEqual(manual_res.get("route"), "manual")
        self.assertEqual(manual_res.get("status"), "MANUAL_QUEUE")
        self.assertIn("verdict", manual_res.get("hiring_manager_audit", {}))
        self.assertTrue(manual_res.get("tailored_pdf_path", "").endswith(".pdf"))

        auto_res = graph.invoke(
            {
                "job_id": "test456",
                "platform": "wellfound",
                "title": "Fullstack AI Engineer",
                "company": "StartupAI",
                "url": "https://wellfound.com/jobs/456",
                "location": "Remote (India)",
                "jd_text": "Python, Next.js, LangGraph, RAG systems.",
                "dry_run": True,
            }
        )
        self.assertEqual(auto_res.get("route"), "auto")
        self.assertEqual(auto_res.get("status"), "DRY_RUN")

    def test_watcher_active_hours_enforced(self) -> None:
        class DummyEngine:
            config = self.config

        daemon = UnifiedWatcherDaemon(DummyEngine())  # type: ignore
        tz = ZoneInfo("Asia/Kolkata")
        in_window = datetime(2026, 12, 14, 14, 0, tzinfo=tz)
        out_window = datetime(2026, 12, 14, 23, 30, tzinfo=tz)
        self.assertTrue(daemon.is_within_active_window(in_window))
        self.assertFalse(daemon.is_within_active_window(out_window))

    def test_prefilter_blocks_internshala_and_low_salary(self) -> None:
        res_internshala = _deterministic_prefilter(
            {
                "platform": "career_page",
                "title": "AI Engineer",
                "url": "https://internshala.com/job/detail/ai-engineer-123",
                "jd_text": "Python and FastAPI role",
            },
            self.config,
        )
        self.assertTrue(res_internshala.get("filtered_out"))

        res_low_ctc = _deterministic_prefilter(
            {
                "platform": "career_page",
                "title": "Backend Engineer",
                "url": "https://example.com/jobs/1",
                "jd_text": "Compensation: 4 - 6 LPA for Python backend developer.",
            },
            self.config,
        )
        self.assertTrue(res_low_ctc.get("filtered_out"))

    def test_sort_records_priority_date_then_score(self) -> None:
        r1 = JobRecord(id="1", platform="a", title="A", company="C", url="u1", match_score=80, discovered_at="2026-12-18T10:00:00+00:00")
        r2 = JobRecord(id="2", platform="a", title="B", company="C", url="u2", match_score=90, discovered_at="2026-12-18T08:00:00+00:00")
        r3 = JobRecord(id="3", platform="a", title="C", company="C", url="u3", match_score=80, discovered_at="2026-12-18T12:00:00+00:00")
        r4 = JobRecord(id="4", platform="a", title="D", company="C", url="u4", match_score=70, discovered_at="2026-12-19T06:00:00+00:00")
        ordered = sort_records_priority([r1, r2, r3, r4])
        self.assertEqual([r.id for r in ordered], ["4", "2", "3", "1"])

    def test_daily_error_log_roundtrip(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            log_error("portal.submit", "CAPTCHA detected", job_id="j1", platform="ashby", reports_dir=Path(tmp))
            entries = read_error_logs(reports_dir=Path(tmp))
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["job_id"], "j1")
            self.assertEqual(entries[0]["source"], "portal.submit")

    def test_state_manager_save_preserves_concurrent_dashboard_actions(self) -> None:
        import tempfile
        from src.state.state_manager import StateManager

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "applications.json"
            dash_path = Path(tmp) / "data.js"

            init_mgr = StateManager(state_path=state_path, dashboard_data_path=dash_path, on_save_hooks=[])
            init_mgr.upsert(JobRecord(id="j1", platform="linkedin", title="AI Eng", company="A", url="u1", status="MANUAL_QUEUE"))
            init_mgr.upsert(JobRecord(id="j2", platform="linkedin", title="BE Eng", company="B", url="u2", status="MANUAL_QUEUE"))
            init_mgr.save(trigger_hooks=False)

            watcher_mgr = StateManager(state_path=state_path, dashboard_data_path=dash_path, on_save_hooks=[])
            dash_mgr = StateManager(state_path=state_path, dashboard_data_path=dash_path, on_save_hooks=[])

            # Dashboard user marks j1 applied and rejects j2 while watcher is mid-sweep
            dash_mgr.mark_applied("j1", notes="Applied manually")
            dash_mgr.reject_job("j2", reason="Rejected via dashboard")

            # Watcher upserts a newly discovered job j3 and saves
            watcher_mgr.upsert(JobRecord(id="j3", platform="wellfound", title="ML Eng", company="C", url="u3", status="APPLIED"))
            watcher_mgr.save(trigger_hooks=False)

            reloaded = StateManager(state_path=state_path, dashboard_data_path=dash_path, on_save_hooks=[])
            self.assertEqual(reloaded.records["j1"].status, "APPLIED")
            self.assertEqual(reloaded.records["j2"].status, "FILTERED_OUT")
            self.assertEqual(reloaded.records["j3"].status, "APPLIED")

    def test_linkedin_card_parser_filters_noise_and_extracts_id(self) -> None:
        from src.legacy_bridge import import_legacy

        legacy_disc = import_legacy("src.discovery")
        self.assertTrue(legacy_disc._is_linkedin_noise_text("45 school alumni work here"))
        self.assertTrue(legacy_disc._is_linkedin_noise_text("Posted 54 minutes ago"))
        self.assertFalse(legacy_disc._is_linkedin_noise_text("Applied AI Engineer II"))

        self.assertEqual(
            legacy_disc._extract_linkedin_job_id("/jobs/view/4504698812/?trk=abc", ""),
            "4504698812",
        )
        self.assertEqual(
            legacy_disc._extract_linkedin_job_id("", "urn:li:fsd_jobPosting:4504974387"),
            "4504974387",
        )

        # Noise lines like alumni / posted ago must not become title or company
        title, company, location = legacy_disc._parse_linkedin_card_metadata(
            {
                "titleRaw": "45 school alumni work here",
                "lines": [
                    "45 school alumni work here",
                    "Posted 54 minutes ago",
                    "Applied AI Engineer II (Verified job)",
                    "Deloitte",
                    "Hyderabad, Telangana, India",
                ],
            }
        )
        self.assertEqual(title, "Applied AI Engineer II")
        self.assertEqual(company, "Deloitte")
        self.assertEqual(location, "Hyderabad, Telangana, India")


if __name__ == "__main__":
    unittest.main()
