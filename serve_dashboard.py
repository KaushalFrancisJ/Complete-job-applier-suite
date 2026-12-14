"""Local HTTP server for the Unified Job Suite Dashboard (auto-applied + manual-apply LaTeX PDFs)."""

from __future__ import annotations

import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from src.state.state_manager import StateManager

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
            self._send_json(
                200,
                {
                    "counts": mgr.summary_counts(),
                    "applications": [vars(r) for r in mgr.records.values()],
                },
            )
            return
        if req_path.startswith("/resumes/") or req_path.startswith("/templates/"):
            rel = req_path.lstrip("/")
            target = (ROOT_DIR / rel).resolve()
            if str(target).startswith(str(ROOT_DIR.resolve())):
                self._serve_file(target)
                return

        self.send_error(404, "Not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/mark_applied":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw)
            job_id = payload.get("id", "")
            notes = payload.get("notes", "Marked applied via dashboard")
            mgr = StateManager(ROOT_DIR / "state" / "applications.json", ROOT_DIR / "dashboard" / "data.js")
            rec = mgr.mark_applied(job_id, notes=notes)
            if rec is None:
                self._send_json(404, {"ok": False, "error": "Job ID not found"})
                return
            self._send_json(200, {"ok": True, "id": rec.id, "status": rec.status})
            return

        self.send_error(404, "Not found")


def run_server(host: str = "127.0.0.1", port: int = 8090) -> None:
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"Unified Job Suite Dashboard running at http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    run_server()
