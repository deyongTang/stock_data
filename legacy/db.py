"""Temporary REF-001 compatibility wrapper for :mod:`astock.db.connection`."""

from _compat import enable_src_package

enable_src_package()

from astock.db.connection import DB_PATH, SCHEMA_PATH, get_conn, init_db, log_fetch

__all__ = ["DB_PATH", "SCHEMA_PATH", "get_conn", "init_db", "log_fetch"]


if __name__ == "__main__":
    init_db()
