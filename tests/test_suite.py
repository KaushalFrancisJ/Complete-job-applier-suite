"""Unit tests for the unified Complete Job Applier Suite."""

import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src.engine import load_config, load_cv_text
from src.graph.workflow import build_job_graph
from src.llm.schemas import TailoredResumeContent
from src.resume.latex_builder import fact_check_tailored_content, get_pdf_page_count
from src.state.state_manager import generate_job_id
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


if __name__ == "__main__":
    unittest.main()
