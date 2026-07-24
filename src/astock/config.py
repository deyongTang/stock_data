"""Stable repository paths and explicit runtime overrides."""

from __future__ import annotations

import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "a_stock.db"
DEFAULT_SCHEMA_PATH = PROJECT_ROOT / "schema.sql"


def _path_from_env(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else default


def database_path() -> Path:
    """Return the database path, optionally overridden by ``ASTOCK_DB_PATH``."""
    return _path_from_env("ASTOCK_DB_PATH", DEFAULT_DB_PATH)


def schema_path() -> Path:
    """Return the schema path, optionally overridden by ``ASTOCK_SCHEMA_PATH``."""
    return _path_from_env("ASTOCK_SCHEMA_PATH", DEFAULT_SCHEMA_PATH)
