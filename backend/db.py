"""轻量 SQLite 存储：论文发现（feed）条目与用户反馈。

为什么单独一个库：Chroma 存向量，适合检索；点赞/踩、拉取时间、已读状态这类
"关系型的小状态"放 SQLite 更直接，也便于重启后保留（Chroma 不适合频繁小写入）。

表结构：
    feed_items(arxiv_id TEXT PRIMARY KEY, title, abstract, authors, categories,
               published, updated, comment, github_url, fetched_at)
    feedback(arxiv_id TEXT PRIMARY KEY, vote INTEGER, reason TEXT, created_at)

调用方用 `configure(db_path)` 指一次路径即可；测试里指到 tmp_path。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_DB_PATH: Path | None = None
_LOCK = threading.Lock()


def configure(db_path: str | Path) -> None:
    """设置数据库文件路径（父目录会自动创建）。"""
    global _DB_PATH
    _DB_PATH = Path(db_path)


def db_path() -> Path:
    if _DB_PATH is None:
        raise RuntimeError("db.configure() 还没有调用")
    return _DB_PATH


SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_items (
    arxiv_id    TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    abstract    TEXT,
    authors     TEXT,
    categories  TEXT,
    published   TEXT,
    updated     TEXT,
    comment     TEXT,
    github_url  TEXT,
    github_status TEXT DEFAULT '',
    github_stars  INTEGER DEFAULT 0,
    fetched_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    arxiv_id   TEXT PRIMARY KEY,
    vote       INTEGER NOT NULL,
    reason     TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feed_published ON feed_items(published);
"""


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    """建表（幂等），应用启动时调用一次；旧库自动补列。"""
    with _LOCK, _connect() as connection:
        connection.executescript(SCHEMA)
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(feed_items)").fetchall()
        }
        if "github_status" not in columns:
            connection.execute(
                "ALTER TABLE feed_items ADD COLUMN github_status TEXT DEFAULT ''"
            )
        if "github_stars" not in columns:
            connection.execute(
                "ALTER TABLE feed_items ADD COLUMN github_stars INTEGER DEFAULT 0"
            )


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_items(items: list[dict]) -> int:
    """写入或更新一批 feed 条目，返回写入条数。"""
    if not items:
        return 0
    stamp = _now()
    rows = [
        (
            item["arxiv_id"], item.get("title", ""), item.get("abstract", ""),
            item.get("authors", ""), item.get("categories", ""), item.get("published", ""),
            item.get("updated", ""), item.get("comment", ""), item.get("github_url", ""),
            item.get("github_status", ""), int(item.get("github_stars") or 0),
            stamp,
        )
        for item in items
    ]
    with _LOCK, _connect() as connection:
        connection.executemany(
            "INSERT INTO feed_items "
            "(arxiv_id, title, abstract, authors, categories, published, updated, comment, "
            " github_url, github_status, github_stars, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(arxiv_id) DO UPDATE SET "
            "title=excluded.title, abstract=excluded.abstract, authors=excluded.authors, "
            "categories=excluded.categories, published=excluded.published, "
            "updated=excluded.updated, comment=excluded.comment, "
            "github_url=excluded.github_url, github_status=excluded.github_status, "
            "github_stars=excluded.github_stars, fetched_at=excluded.fetched_at",
            rows,
        )
    return len(rows)


def list_items(limit: int = 50) -> list[dict]:
    with _LOCK, _connect() as connection:
        cursor = connection.execute(
            "SELECT * FROM feed_items ORDER BY published DESC LIMIT ?", (max(1, limit),)
        )
        return [dict(row) for row in cursor.fetchall()]


def get_item(arxiv_id: str) -> dict | None:
    with _LOCK, _connect() as connection:
        row = connection.execute(
            "SELECT * FROM feed_items WHERE arxiv_id = ?", (arxiv_id,)
        ).fetchone()
        return dict(row) if row else None


def set_vote(arxiv_id: str, vote: int, reason: str = "") -> dict:
    """vote: 1 = 感兴趣，-1 = 不感兴趣，0 = 取消。"""
    vote = 1 if vote > 0 else (-1 if vote < 0 else 0)
    with _LOCK, _connect() as connection:
        if vote == 0:
            connection.execute("DELETE FROM feedback WHERE arxiv_id = ?", (arxiv_id,))
        else:
            connection.execute(
                "INSERT INTO feedback (arxiv_id, vote, reason, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(arxiv_id) DO UPDATE SET vote=excluded.vote, "
                "reason=excluded.reason, created_at=excluded.created_at",
                (arxiv_id, vote, reason, _now()),
            )
    return {"arxiv_id": arxiv_id, "vote": vote}


def votes() -> dict[str, int]:
    with _LOCK, _connect() as connection:
        cursor = connection.execute("SELECT arxiv_id, vote FROM feedback")
        return {row["arxiv_id"]: row["vote"] for row in cursor.fetchall()}


def stats() -> dict:
    with _LOCK, _connect() as connection:
        total = connection.execute("SELECT COUNT(*) AS n FROM feed_items").fetchone()["n"]
        up = connection.execute("SELECT COUNT(*) AS n FROM feedback WHERE vote > 0").fetchone()["n"]
        down = connection.execute("SELECT COUNT(*) AS n FROM feedback WHERE vote < 0").fetchone()["n"]
        latest = connection.execute(
            "SELECT MAX(fetched_at) AS t FROM feed_items"
        ).fetchone()["t"]
    return {"items": total, "upvotes": up, "downvotes": down, "last_fetched": latest}


def clear() -> None:
    """测试/重置用：清空两张表。"""
    with _LOCK, _connect() as connection:
        connection.execute("DELETE FROM feed_items")
        connection.execute("DELETE FROM feedback")
