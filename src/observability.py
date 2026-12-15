"""Arize Phoenix OpenTelemetry tracing setup for LangGraph, LLMs, discovery, and apply steps."""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

logger = logging.getLogger(__name__)

_TRACER: Any = None
_INITIALIZED = False


def init_phoenix_tracing(
    project_name: str = "complete-job-applier-suite",
    endpoint: Optional[str] = None,
) -> Any:
    """Initialize Arize Phoenix OTEL tracing with OpenInference LangChain/LangGraph auto-instrumentation."""
    global _TRACER, _INITIALIZED
    if _INITIALIZED:
        return _TRACER

    _INITIALIZED = True
    collector = endpoint or os.environ.get("PHOENIX_COLLECTOR_ENDPOINT", "http://127.0.0.1:6006/v1/traces")
    try:
        from opentelemetry import trace
        from phoenix.otel import register

        register(
            project_name=project_name,
            endpoint=collector,
            batch=True,
            auto_instrument=True,
            verbose=False,
        )
        _TRACER = trace.get_tracer("complete-job-applier-suite")
        logger.info("Arize Phoenix tracing initialized (project=%s, endpoint=%s)", project_name, collector)
    except Exception as exc:
        logger.warning("Arize Phoenix tracing unavailable (%s); continuing without tracing.", exc)
        _TRACER = None
    return _TRACER


@contextmanager
def trace_span(name: str, attributes: Optional[Dict[str, Any]] = None) -> Iterator[Any]:
    """Create a child OpenTelemetry span if Phoenix tracing is active; no-op otherwise."""
    if _TRACER is None:
        yield None
        return

    with _TRACER.start_as_current_span(name) as span:
        span.set_attribute("openinference.span.kind", "CHAIN")
        if attributes:
            for k, v in attributes.items():
                if v is not None:
                    span.set_attribute(k, str(v) if not isinstance(v, (bool, int, float, str)) else v)
        try:
            yield span
        except Exception as exc:
            try:
                from opentelemetry.trace import Status, StatusCode

                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, str(exc)))
            except Exception:
                pass
            raise
