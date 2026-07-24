"""
db.py - 数据库连接与初始化

Java类比：
- sqlite3.connect(...)  约等于 DriverManager.getConnection(...)
- conn.cursor()         约等于 Statement / PreparedStatement
- with conn: ...        约等于 try-with-resources，自动commit/rollback
- Python没有连接池的强制要求，小项目直接每次开关连接即可（SQLite是文件数据库，
  开销很小，不像MySQL要考虑连接池）
"""

import sqlite3
from pathlib import Path
from contextlib import contextmanager

# 数据库文件路径，和Java里配置 application.yml 的 jdbc url 是一个意思
DB_PATH = Path(__file__).parent / "a_stock.db"
SCHEMA_PATH = Path(__file__).parent / "schema.sql"


@contextmanager
def get_conn():
    """
    获取数据库连接的上下文管理器。
    用法：
        with get_conn() as conn:
            conn.execute(...)
    等价于Java的 try (Connection conn = ...) { ... }
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # 让查询结果可以像dict一样按列名取值，类似ResultSet
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL模式：允许一边有脚本在写（比如后台抓取），一边用DB Browser或另一个脚本读，
    # 不会互相报"database is locked"。只有我们自己单机用，不需要更复杂的并发控制。
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """执行schema.sql，创建所有表。类似Flyway跑一次migration脚本。"""
    with get_conn() as conn:
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())
    print(f"数据库已初始化: {DB_PATH}")


def log_fetch(task_name: str, code: str, status: str, message: str = ""):
    """写入抓取日志，方便排查哪些股票抓取失败了"""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO fetch_log (task_name, code, status, message) VALUES (?, ?, ?, ?)",
            (task_name, code, status, message),
        )


if __name__ == "__main__":
    init_db()
