"""Namespace-safe loader for importing `job-applier-custom/src/*` alongside root `src/*`."""

from __future__ import annotations

import contextlib
import importlib
import sys
from pathlib import Path
from typing import Any, Dict, Iterator

ROOT_DIR = Path(__file__).resolve().parents[1]
JOB_APPLIER_DIR = ROOT_DIR / "job-applier-custom"

_LEGACY_MODULES: Dict[str, Any] = {}


@contextlib.contextmanager
def legacy_src_context() -> Iterator[None]:
    """Temporarily swap `src.*` in sys.modules to `job-applier-custom/src/*`."""
    saved_root = {
        k: sys.modules.pop(k)
        for k in list(sys.modules)
        if k == "src" or k.startswith("src.")
    }
    sys.modules.update(_LEGACY_MODULES)
    legacy_path = str(JOB_APPLIER_DIR)
    added_path = False
    if legacy_path not in sys.path:
        sys.path.insert(0, legacy_path)
        added_path = True
    try:
        yield
    finally:
        for k in list(sys.modules):
            if k == "src" or k.startswith("src."):
                _LEGACY_MODULES[k] = sys.modules.pop(k)
        if added_path and legacy_path in sys.path:
            sys.path.remove(legacy_path)
        sys.modules.update(saved_root)


def import_legacy(module_name: str) -> Any:
    """Import a module from `job-applier-custom` (e.g. 'src.discovery') without colliding with root `src`."""
    with legacy_src_context():
        return importlib.import_module(module_name)
