"""Unified state persistence and deduplication for auto-apply and manual-apply queues."""

from src.state.state_manager import JobRecord, StateManager, generate_job_id

__all__ = ["JobRecord", "StateManager", "generate_job_id"]
