"""Unified CLI entrypoint for Complete Job Applier Suite."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from src.engine import UnifiedJobSuiteEngine
from src.observability import init_phoenix_tracing
from src.watcher import UnifiedWatcherDaemon

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified LangGraph Job Applier & Evaluator Suite")
    parser.add_argument("--once", action="store_true", help="Run a single discovery + evaluation + apply sweep")
    parser.add_argument("--watch", action="store_true", help="Run continuous watcher daemon (active_hours enforced)")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without live browser or external submissions")
    parser.add_argument("--platform", type=str, default=None, help="Filter to a single platform (e.g. wellfound, linkedin, career_page)")
    parser.add_argument("--max-jobs", type=int, default=40, help="Max new jobs to process per sweep")
    parser.add_argument("--dashboard", action="store_true", help="Launch the local unified dashboard server")
    args = parser.parse_args()

    if args.dashboard:
        from serve_dashboard import run_server

        run_server()
        return 0

    init_phoenix_tracing()
    engine = UnifiedJobSuiteEngine(config_path=Path("config.json"))
    if args.watch:
        daemon = UnifiedWatcherDaemon(engine)
        daemon.start_loop(dry_run=args.dry_run, platform_filter=args.platform)
        return 0

    counts = engine.run_sweep(
        dry_run=args.dry_run,
        platform_filter=args.platform,
        max_jobs=args.max_jobs,
    )
    print(f"Sweep complete. Summary counts: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
