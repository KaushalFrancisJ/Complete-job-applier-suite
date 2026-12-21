"""Local HTTP server for the Unified Job Suite Dashboard (auto-applied + manual-apply LaTeX PDFs)."""

from __future__ import annotations

import json
import mimetypes
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from src.engine import load_config
from src.error_log import read_error_logs
from src.portal_applier import prepare_portal_form, submit_portal_form
from src.state.state_manager import StateManager, sort_records_priority

ROOT_DIR = Path(__file__).resolve().parent


class DashboardHandler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(404, "File not found")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        req_path = unquote(parsed.path)

        if req_path in ("/", "/index.html"):
            self._serve_file(ROOT_DIR / "dashboard" / "index.html")
            return
        if req_path == "/data.js":
            self._serve_file(ROOT_DIR / "dashboard" / "data.js")
            return
        if req_path == "/api/state":
            mgr = StateManager(ROOT_DIR / "state" / "applications.json", ROOT_DIR / "dashboard" / "data.js")
            sorted_recs = sort_records_priority(list(mgr.records.values()))
            self._send_json(
                200,
                {
                    "counts": mgr.summary_counts(),
                    "applications": [asdict(r) for r in sorted_recs],
                },
            )
            return
        if req_path == "/api/errors":
            self._send_json(200, {"errors": read_error_logs(limit=200, days=7)})
            return
        if req_path.startswith("/resumes/") or req_path.startswith("/templates/"):
            rel = req_path.lstrip("/")
            target = (ROOT_DIR / rel).resolve()
            if str(target).startswith(str(ROOT_DIR.resolve())):
                self._serve_file(target)
                return

        self.send_error(404, "Not found")

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        return json.loads(raw)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        payload = self._read_json_body()
        mgr = StateManager(ROOT_DIR / "state" / "applications.json", ROOT_DIR / "dashboard" / "data.js")

        if parsed.path == "/api/mark_applied":
            job_id = payload.get("id", "")
            notes = payload.get("notes", "Marked applied via dashboard")
            rec = mgr.mark_applied(job_id, notes=notes)
            if rec is None:
                self._send_json(404, {"ok": False, "error": "Job ID not found"})
                return
            self._send_json(200, {"ok": True, "id": rec.id, "status": rec.status})
            return

        if parsed.path == "/api/reject_job":
            job_id = payload.get("id", "")
            reason = payload.get("reason", "Rejected via dashboard")
            rec = mgr.reject_job(job_id, reason=reason)
            if rec is None:
                self._send_json(404, {"ok": False, "error": "Job ID not found"})
                return
            self._send_json(200, {"ok": True, "id": rec.id, "status": rec.status})
            return

        if parsed.path == "/api/prepare_form":
            job_id = payload.get("id", "")
            rec = mgr.records.get(job_id)
            if rec is None:
                self._send_json(404, {"ok": False, "error": "Job ID not found"})
                return
            cfg = load_config(ROOT_DIR / "config.json")
            ok, fields, msg = prepare_portal_form(rec, cfg)
            if ok:
                rec.form_draft = fields
                rec.status = "REVIEW_PENDING"
                rec.portal_error = ""
                rec.notes = msg
            else:
                rec.status = "ACTION_REQUIRED"
                rec.portal_error = msg
                rec.notes = msg
            mgr.upsert(rec)
            mgr.save()
            self._send_json(200 if ok else 422, {"ok": ok, "status": rec.status, "message": msg, "form_draft": rec.form_draft})
            return

        if parsed.path == "/api/submit_form":
            job_id = payload.get("id", "")
            rec = mgr.records.get(job_id)
            if rec is None:
                self._send_json(404, {"ok": False, "error": "Job ID not found"})
                return
            form_draft = payload.get("form_draft", rec.form_draft or [])
            rec.form_draft = form_draft
            cfg = load_config(ROOT_DIR / "config.json")
            ok, msg = submit_portal_form(rec, cfg, form_draft)
            if ok:
                rec.status = "APPLIED"
                rec.portal_error = ""
                rec.notes = msg
            else:
                rec.status = "ACTION_REQUIRED"
                rec.portal_error = msg
                rec.notes = msg
            mgr.upsert(rec)
            mgr.save()
            self._send_json(200 if ok else 422, {"ok": ok, "status": rec.status, "message": msg})
            return

        self.send_error(404, "Not found")


def run_server(host: str = "127.0.0.1", port: int = 8090) -> None:
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"Unified Job Suite Dashboard running at http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    run_server()
