"""Stable runtime paths and explicit overrides for source and wheel installs."""

from __future__ import annotations

import os
from pathlib import Path


class ConfigurationError(RuntimeError):
    """Raised when runtime data paths cannot be resolved safely."""


def _absolute_env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    if value is None:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ConfigurationError(f"{name} 必须是绝对路径，避免依赖当前工作目录: {value}")
    return path.resolve()


def _source_tree_root() -> Path | None:
    """Find a repository root only when this package is running from source."""
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "pyproject.toml").is_file() and (candidate / "schema.sql").is_file():
            return candidate
    return None


def project_root() -> Path:
    """Return an explicit or source-tree project root, never guess in a wheel."""
    configured = _absolute_env_path("ASTOCK_PROJECT_ROOT")
    if configured is not None:
        if not configured.is_dir():
            raise ConfigurationError(f"ASTOCK_PROJECT_ROOT 不是目录: {configured}")
        return configured
    source_root = _source_tree_root()
    if source_root is not None:
        return source_root
    raise ConfigurationError(
        "无法从已安装包定位项目根目录；请设置 ASTOCK_PROJECT_ROOT，或分别设置 "
        "ASTOCK_DB_PATH 和 ASTOCK_SCHEMA_PATH（均须为绝对路径）。"
    )


def database_path() -> Path:
    """Return the database path, optionally overridden by ``ASTOCK_DB_PATH``."""
    configured = _absolute_env_path("ASTOCK_DB_PATH")
    return configured if configured is not None else project_root() / "a_stock.db"


def schema_path() -> Path:
    """Return the schema path, optionally overridden by ``ASTOCK_SCHEMA_PATH``."""
    configured = _absolute_env_path("ASTOCK_SCHEMA_PATH")
    return configured if configured is not None else project_root() / "schema.sql"
