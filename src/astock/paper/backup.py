"""模拟盘 SQLite 账本在线热备与滚动清理模块（纯标准库，严禁备份至共享云盘目录）。"""

from __future__ import annotations

import gzip
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .engine import PaperError, SHANGHAI_TZ, _project_root

_BACKUP_RE = re.compile(r"^paper_ledger_(\d{8})\.db\.gz$")


def default_paper_backup_dir() -> Path:
    return _project_root() / "var" / "backups" / "paper"


def _assert_not_in_shared_dir(backup_dir: Path, sync_dir: Path | None) -> None:
    if sync_dir is None:
        return
    b_res = backup_dir.expanduser().resolve()
    s_res = sync_dir.expanduser().resolve()
    if b_res == s_res or b_res.is_relative_to(s_res):
        raise PaperError(
            f"账本备份目录({b_res})严禁位于 Google Drive 共享同步目录({s_res})内，防止泄露全部账户数据"
        )


def backup_ledger_db(
    ledger_db_path: Path,
    *,
    backup_dir: Path | None = None,
    keep_days: int = 14,
    sync_dir: Path | None = None,
    target_date: str | None = None,
) -> dict[str, Any]:
    """使用 SQLite 在线 backup() API 产出 gzip 压缩热备并滚动清理过期备份。"""
    target_dir = Path(backup_dir).expanduser() if backup_dir is not None else default_paper_backup_dir()
    _assert_not_in_shared_dir(target_dir, sync_dir)

    src_path = Path(ledger_db_path).resolve()
    if not src_path.is_file():
        raise PaperError(f"模拟盘账本不存在，无法备份：{src_path}")

    if target_date:
        date_tag = target_date.strip().replace("-", "")[:8]
    else:
        date_tag = datetime.now(SHANGHAI_TZ).strftime("%Y%m%d")
    if len(date_tag) != 8 or not date_tag.isdigit():
        raise PaperError(f"非法备份日期标签：{target_date!r}")

    target_dir.mkdir(parents=True, exist_ok=True)
    out_gz = target_dir / f"paper_ledger_{date_tag}.db.gz"

    fd, tmp_db_name = tempfile.mkstemp(prefix=".paper_bk_", suffix=".db", dir=str(target_dir))
    os.close(fd)
    tmp_db_path = Path(tmp_db_name)
    tmp_gz_path = target_dir / f".paper_ledger_{date_tag}.tmp.{os.getpid()}.gz"
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(tmp_db_path)
        src_conn.backup(dst_conn)
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None

        raw_bytes = tmp_db_path.read_bytes()
        with gzip.open(tmp_gz_path, "wb", compresslevel=6) as gz:
            gz.write(raw_bytes)
        os.replace(tmp_gz_path, out_gz)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
        for p in (tmp_db_path, tmp_gz_path):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    # 滚动清理：按日期倒序保留最近 keep_days 份备份
    keep = max(1, int(keep_days))
    existing: list[tuple[str, Path]] = []
    for p in target_dir.iterdir():
        if not p.is_file():
            continue
        m = _BACKUP_RE.match(p.name)
        if m:
            existing.append((m.group(1), p))
    existing.sort(key=lambda x: x[0], reverse=True)
    pruned: list[str] = []
    for _, old_path in existing[keep:]:
        try:
            old_path.unlink()
            pruned.append(old_path.name)
        except OSError:
            pass

    return {
        "status": "ok",
        "backup_path": str(out_gz),
        "raw_bytes": len(raw_bytes),
        "gz_bytes": out_gz.stat().st_size,
        "kept": min(len(existing), keep),
        "pruned": pruned,
    }
