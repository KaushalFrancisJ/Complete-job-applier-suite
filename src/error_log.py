"""Daily structured error logger for career portal and pipeline errors needing attention."""

from __future__ import annotations

import json
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
REPORTS_DIR = ROOT_DIR / "reports"


def get_error_log_path(date_str: Optional[str] = None, reports_dir: Path = REPORTS_DIR) -> Path:
    day = date_str or datetime.now(timezone.utc).date().isoformat()
    reports_dir.mkdir(parents=True, exist_ok=True)
    return reports_dir / f"errors_{day}.jsonl"


def log_error(
    source: str,
    message: str,
    *,
    job_id: str = "",
    platform: str = "",
    title: str = "",
    company: str = "",
    url: str = "",
    exc: Optional[BaseException] = None,
    details: Optional[Dict[str, Any]] = None,
    reports_dir: Path = REPORTS_DIR,
) -> Dict[str, Any]:
    """Append a structured error entry to today's daily error log file (reports/errors_YYYY-MM-DD.jsonl)."""
    now = datetime.now(timezone.utc)
    entry: Dict[str, Any] = {
        "timestamp": now.isoformat(),
        "source": source,
        "message": message,
        "job_id": job_id,
        "platform": platform,
        "title": title,
        "company": company,
        "url": url,
        "details": details or {},
    }
    if exc is not None:
        entry["exception"] = f"{type(exc).__name__}: {exc}"
        entry["traceback"] = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-1500:]

    path = get_error_log_path(now.date().isoformat(), reports_dir=reports_dir)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_error_logs(limit: int = 200, days: int = 7, reports_dir: Path = REPORTS_DIR) -> List[Dict[str, Any]]:
    """Read recent daily error log entries, newest first."""
    if not reports_dir.exists():
        return []
    files = sorted(reports_dir.glob("errors_*.jsonl"), reverse=True)[:days]
    entries: List[Dict[str, Any]] = []
    for f in files:
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError:
            continue
    entries.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
    return entries[:limit]
