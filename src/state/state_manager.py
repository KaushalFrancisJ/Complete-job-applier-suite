"""Persistent JSON state manager with unified ID/URL deduplication, dashboard sync, and post-save git hook."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)
ROOT_DIR = Path(__file__).resolve().parents[2]


def generate_job_id(platform: str, title: str, company: str, url: str = "") -> str:
    """Canonical deterministic job ID shared across discovery, LangGraph, and state manager."""
    canonical_url = (url or "").split("?")[0].rstrip("/").lower()
    raw = f"{platform.strip().lower()}:{title.strip().lower()}:{company.strip().lower()}:{canonical_url}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class JobRecord:
    """Unified job application record for both auto-applied and manual-apply jobs."""

    id: str
    platform: str
    title: str
    company: str
    url: str
    location: str = ""
    salary_lpa: Optional[float] = None
    jd_text: str = ""
    status: str = "DISCOVERED"  # APPLIED, MANUAL_QUEUE, QUOTA_EXHAUSTED, FILTERED_OUT, EXPIRED, DRY_RUN
    route: str = "auto"  # "auto" | "manual"
    match_score: int = 0
    archetype: str = ""
    reasoning: str = ""
    pitch_note: str = ""
    hiring_manager_audit: Dict[str, Any] = field(default_factory=dict)
    outreach_message: str = ""
    tailored_tex_path: str = ""
    tailored_pdf_path: str = ""
    notes: str = ""
    form_draft: List[Dict[str, Any]] = field(default_factory=list)
    portal_error: str = ""
    discovered_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def sort_records_priority(records: List[JobRecord]) -> List[JobRecord]:
    """Sort jobs by newest date first, then highest match_score, then newest timestamp."""
    return sorted(
        records,
        key=lambda r: (
            (r.discovered_at or r.updated_at or "")[:10],
            int(r.match_score or 0),
            r.discovered_at or r.updated_at or "",
            r.updated_at or "",
        ),
        reverse=True,
    )


_GIT_SYNC_LOCK = threading.Lock()
_LAST_GIT_SYNC_TS = 0.0


def _merge_remote_state_json(remote: str, branch: str) -> bool:
    """Merge remote state/applications.json with local file, preserving APPLIED and newer records."""
    state_path = ROOT_DIR / "state" / "applications.json"
    dash_path = ROOT_DIR / "dashboard" / "data.js"
    try:
        raw_rem = subprocess.check_output(
            ["git", "show", f"{remote}/{branch}:state/applications.json"],
            cwd=str(ROOT_DIR),
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        rem_apps = json.loads(raw_rem).get("applications", [])
        rem_map = {r["id"]: r for r in rem_apps if isinstance(r, dict) and r.get("id")}
        loc_data = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        loc_apps = loc_data.get("applications", [])
        loc_map = {r["id"]: r for r in loc_apps if isinstance(r, dict) and r.get("id")}
        for k, v in rem_map.items():
            cur = loc_map.get(k)
            if cur is None or (
                cur.get("status") != "APPLIED"
                and (v.get("status") == "APPLIED" or v.get("updated_at", "") > cur.get("updated_at", ""))
            ):
                loc_map[k] = v
        payload = {"updated_at": datetime.now(timezone.utc).isoformat(), "applications": list(loc_map.values())}
        state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        dash_path.write_text(f"window.JOB_SUITE_DATA = {json.dumps(payload, indent=2)};\n", encoding="utf-8")
        return True
    except Exception as exc:
        logger.warning("JSON state merge failed: %s", exc)
        return False


def git_sync_on_dashboard_update(min_interval_sec: int = 0) -> None:
    """Post-save hook: commits & pushes state/applications.json, dashboard/data.js, and reports/ to origin."""
    global _LAST_GIT_SYNC_TS
    cfg_path = ROOT_DIR / "config.json"
    if not cfg_path.exists():
        return
    try:
        git_cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("git_sync", {})
    except Exception:
        return
    if not git_cfg.get("enabled", False):
        return

    now = time.monotonic()
    if now - _LAST_GIT_SYNC_TS < min_interval_sec:
        return

    def _run() -> None:
        global _LAST_GIT_SYNC_TS
        if not _GIT_SYNC_LOCK.acquire(blocking=False):
            return
        try:
            _LAST_GIT_SYNC_TS = time.monotonic()
            remote = str(git_cfg.get("remote", "origin"))
            branch = str(git_cfg.get("branch", "main"))
            paths = ["state/applications.json", "dashboard/data.js", "reports"]
            subprocess.run(["git", "add", *paths], cwd=str(ROOT_DIR), check=False, capture_output=True)
            diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(ROOT_DIR), check=False)
            if diff.returncode == 0:
                return
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            subprocess.run(
                ["git", "commit", "-m", f"chore: sync dashboard state ({ts})"],
                cwd=str(ROOT_DIR),
                check=False,
                capture_output=True,
            )
            push = subprocess.run(
                ["git", "push", remote, branch],
                cwd=str(ROOT_DIR),
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if push.returncode == 0:
                logger.info("Dashboard hook synced state to %s/%s.", remote, branch)
            else:
                stderr = (push.stderr or "").strip()
                logger.warning("Dashboard hook git push failed (%s); attempting pull --rebase & retry...", stderr)
                pull = subprocess.run(
                    ["git", "pull", "--rebase", "--autostash", remote, branch],
                    cwd=str(ROOT_DIR),
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if pull.returncode == 0:
                    retry = subprocess.run(
                        ["git", "push", remote, branch],
                        cwd=str(ROOT_DIR),
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if retry.returncode == 0:
                        logger.info("Dashboard hook synced state to %s/%s after rebase.", remote, branch)
                    else:
                        logger.warning("Dashboard hook git push retry failed: %s", (retry.stderr or "").strip())
                else:
                    subprocess.run(["git", "rebase", "--abort"], cwd=str(ROOT_DIR), check=False, capture_output=True)
                    logger.warning("Dashboard hook git pull --rebase conflicted; merging remote JSON state...")
                    if _merge_remote_state_json(remote, branch):
                        subprocess.run(["git", "add", *paths], cwd=str(ROOT_DIR), check=False, capture_output=True)
                        subprocess.run(
                            ["git", "commit", "-m", f"chore: merge remote dashboard state ({ts})"],
                            cwd=str(ROOT_DIR),
                            check=False,
                            capture_output=True,
                        )
                        m = subprocess.run(
                            ["git", "merge", "-X", "ours", "--no-edit", f"{remote}/{branch}"],
                            cwd=str(ROOT_DIR),
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        if m.returncode == 0:
                            retry2 = subprocess.run(
                                ["git", "push", remote, branch],
                                cwd=str(ROOT_DIR),
                                check=False,
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )
                            if retry2.returncode == 0:
                                logger.info("Dashboard hook synced state to %s/%s after JSON merge.", remote, branch)
                            else:
                                logger.warning("Dashboard hook push after merge failed: %s", (retry2.stderr or "").strip())
                        else:
                            logger.warning("Dashboard hook merge -X ours failed: %s", (m.stderr or "").strip())
        except Exception as exc:
            logger.warning("Dashboard hook git sync error: %s", exc)
        finally:
            _GIT_SYNC_LOCK.release()

    threading.Thread(target=_run, daemon=True).start()


class StateManager:
    """Manages state/applications.json, syncs dashboard/data.js, and fires post-save hooks."""

    def __init__(
        self,
        state_path: Path = Path("state/applications.json"),
        dashboard_data_path: Path = Path("dashboard/data.js"),
        on_save_hooks: Optional[List[Callable[[], None]]] = None,
    ) -> None:
        self.state_path = state_path
        self.dashboard_data_path = dashboard_data_path
        self.on_save_hooks: List[Callable[[], None]] = (
            list(on_save_hooks) if on_save_hooks is not None else [git_sync_on_dashboard_update]
        )
        self.records: Dict[str, JobRecord] = {}
        self._known_urls: set[str] = set()
        self._dirty_ids: set[str] = set()
        self.load()

    def register_save_hook(self, hook: Callable[[], None]) -> None:
        self.on_save_hooks.append(hook)

    def sync_from_remote(self) -> bool:
        """Fetch & pull remote changes (e.g. from another machine) and merge into in-memory state."""
        cfg_path = ROOT_DIR / "config.json"
        if not cfg_path.exists():
            return False
        try:
            git_cfg = json.loads(cfg_path.read_text(encoding="utf-8")).get("git_sync", {})
        except Exception:
            return False
        if not git_cfg.get("enabled", False):
            return False

        remote = str(git_cfg.get("remote", "origin"))
        branch = str(git_cfg.get("branch", "main"))

        if not _GIT_SYNC_LOCK.acquire(timeout=15):
            return False
        try:
            subprocess.run(
                ["git", "fetch", remote, branch],
                cwd=str(ROOT_DIR),
                check=False,
                capture_output=True,
                timeout=30,
            )
            behind = subprocess.run(
                ["git", "rev-list", "--count", f"HEAD..{remote}/{branch}"],
                cwd=str(ROOT_DIR),
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            try:
                behind_count = int((behind.stdout or "0").strip())
            except ValueError:
                behind_count = 0
            if behind_count <= 0:
                return False

            local_snapshot = dict(self.records)
            pull = subprocess.run(
                ["git", "pull", "--rebase", "--autostash", remote, branch],
                cwd=str(ROOT_DIR),
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if pull.returncode != 0:
                subprocess.run(["git", "rebase", "--abort"], cwd=str(ROOT_DIR), check=False, capture_output=True)
                logger.warning("Pre-sweep git pull --rebase conflicted; merging remote JSON state...")
                if _merge_remote_state_json(remote, branch):
                    subprocess.run(
                        ["git", "add", "state/applications.json", "dashboard/data.js"],
                        cwd=str(ROOT_DIR),
                        check=False,
                        capture_output=True,
                    )
                    subprocess.run(
                        ["git", "commit", "-m", "chore: merge remote dashboard state"],
                        cwd=str(ROOT_DIR),
                        check=False,
                        capture_output=True,
                    )
                    m = subprocess.run(
                        ["git", "merge", "-X", "ours", "--no-edit", f"{remote}/{branch}"],
                        cwd=str(ROOT_DIR),
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if m.returncode != 0:
                        logger.warning("Pre-sweep merge -X ours failed: %s", (m.stderr or "").strip())
                        return False
                else:
                    return False

            # Reload pulled state/applications.json and merge with any newer local records
            self.records = {}
            self._known_urls = set()
            self.load()
            for jid, local_rec in local_snapshot.items():
                remote_rec = self.records.get(jid)
                if remote_rec is None:
                    self.records[jid] = local_rec
                    if local_rec.url:
                        self._known_urls.add(local_rec.url.split("?")[0].rstrip("/").lower())
                elif remote_rec.status != "APPLIED" and (
                    local_rec.status == "APPLIED" or local_rec.updated_at > remote_rec.updated_at
                ):
                    self.records[jid] = local_rec

            logger.info("Synced %d remote commit(s) from %s/%s into StateManager.", behind_count, remote, branch)
            return True
        except Exception as exc:
            logger.warning("Pre-sweep git sync error: %s", exc)
            return False
        finally:
            _GIT_SYNC_LOCK.release()

    def _read_disk_records(self) -> Dict[str, JobRecord]:
        if not self.state_path.exists():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            items = raw.get("applications", raw) if isinstance(raw, dict) else raw
            if isinstance(items, dict):
                items = list(items.values())
            loaded: Dict[str, JobRecord] = {}
            for item in items:
                rec = JobRecord(**{k: v for k, v in item.items() if k in JobRecord.__dataclass_fields__})
                loaded[rec.id] = rec
            return loaded
        except Exception:
            return {}

    def _rebuild_known_urls(self) -> None:
        self._known_urls = {
            rec.url.split("?")[0].rstrip("/").lower()
            for rec in self.records.values()
            if rec.url
        }

    def load(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.records = self._read_disk_records()
        self._rebuild_known_urls()
        self._dirty_ids = set()

    def is_known(self, job_id: str, url: str = "") -> bool:
        if job_id in self.records:
            return True
        if url:
            norm = url.split("?")[0].rstrip("/").lower()
            if norm in self._known_urls:
                return True
        return False

    def upsert(self, record: JobRecord) -> None:
        record.updated_at = datetime.now(timezone.utc).isoformat()
        self.records[record.id] = record
        self._dirty_ids.add(record.id)
        if record.url:
            self._known_urls.add(record.url.split("?")[0].rstrip("/").lower())

    def save(self, trigger_hooks: bool = True) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        disk_records = self._read_disk_records()
        merged = dict(disk_records)
        for jid in self._dirty_ids:
            local_rec = self.records.get(jid)
            if local_rec is None:
                continue
            disk_rec = merged.get(jid)
            if disk_rec is None or local_rec.updated_at >= disk_rec.updated_at:
                merged[jid] = local_rec
        self.records = merged
        self._rebuild_known_urls()
        self._dirty_ids = set()

        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "applications": [asdict(r) for r in self.records.values()],
        }
        state_tmp = self.state_path.with_suffix(".json.tmp")
        state_tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(state_tmp, self.state_path)

        self.dashboard_data_path.parent.mkdir(parents=True, exist_ok=True)
        dash_tmp = self.dashboard_data_path.with_suffix(".js.tmp")
        dash_tmp.write_text(
            f"window.JOB_SUITE_DATA = {json.dumps(payload, indent=2)};\n",
            encoding="utf-8",
        )
        os.replace(dash_tmp, self.dashboard_data_path)

        if trigger_hooks:
            for hook in self.on_save_hooks:
                try:
                    hook()
                except Exception as exc:
                    logger.warning("StateManager save hook error: %s", exc)

    def mark_applied(self, job_id: str, notes: str = "") -> Optional[JobRecord]:
        rec = self.records.get(job_id)
        if not rec:
            return None
        rec.status = "APPLIED"
        rec.portal_error = ""
        if notes:
            rec.notes = notes
        self.upsert(rec)
        self.save()
        return rec

    def reject_job(self, job_id: str, reason: str = "Rejected via dashboard") -> Optional[JobRecord]:
        rec = self.records.get(job_id)
        if not rec:
            return None
        rec.status = "FILTERED_OUT"
        rec.route = "skip"
        rec.reasoning = reason
        rec.notes = reason
        self.upsert(rec)
        self.save()
        return rec

    def get_by_status(self, status: str) -> List[JobRecord]:
        return [r for r in self.records.values() if r.status == status]

    def summary_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for r in self.records.values():
            counts[r.status] = counts.get(r.status, 0) + 1
        return counts
