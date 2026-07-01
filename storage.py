"""SQLite persistence for Provenance Guard.

Two tables:
  - submissions: the current state of each classified piece of text (needed so
    the appeal flow can look a submission up by content_id and change its status).
  - audit_log:   an append-only, structured record of every decision and appeal.

SQLite is part of the Python standard library, so there is nothing to install.
"""

import json
import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.environ.get("PROVENANCE_DB", "provenance.db")


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Create tables if they do not already exist. Safe to call on every boot."""
    with _conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                content_id          TEXT PRIMARY KEY,
                creator_id          TEXT NOT NULL,
                text                TEXT NOT NULL,
                attribution         TEXT NOT NULL,
                confidence          REAL NOT NULL,
                llm_score           REAL NOT NULL,
                stylometric_score   REAL NOT NULL,
                status              TEXT NOT NULL,
                appeal_reasoning    TEXT,
                created_at          TEXT NOT NULL,
                appealed_at         TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                content_id          TEXT NOT NULL,
                creator_id          TEXT NOT NULL,
                timestamp           TEXT NOT NULL,
                event               TEXT NOT NULL,
                attribution         TEXT NOT NULL,
                confidence          REAL NOT NULL,
                llm_score           REAL NOT NULL,
                stylometric_score   REAL NOT NULL,
                status              TEXT NOT NULL,
                appeal_reasoning    TEXT
            )
            """
        )


def create_submission(record: dict):
    """Insert a freshly classified submission and mirror it into the audit log."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO submissions
                (content_id, creator_id, text, attribution, confidence,
                 llm_score, stylometric_score, status, appeal_reasoning,
                 created_at, appealed_at)
            VALUES (:content_id, :creator_id, :text, :attribution, :confidence,
                    :llm_score, :stylometric_score, :status, NULL,
                    :created_at, NULL)
            """,
            record,
        )
    _append_log(
        {
            "content_id": record["content_id"],
            "creator_id": record["creator_id"],
            "timestamp": record["created_at"],
            "event": "classified",
            "attribution": record["attribution"],
            "confidence": record["confidence"],
            "llm_score": record["llm_score"],
            "stylometric_score": record["stylometric_score"],
            "status": record["status"],
            "appeal_reasoning": None,
        }
    )


def get_submission(content_id: str):
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM submissions WHERE content_id = ?", (content_id,)
        ).fetchone()
    return dict(row) if row else None


def record_appeal(content_id: str, reasoning: str, timestamp: str):
    """Flip a submission to under_review and log the appeal beside its original
    classification. Returns the updated submission, or None if not found."""
    sub = get_submission(content_id)
    if sub is None:
        return None
    with _conn() as conn:
        conn.execute(
            """
            UPDATE submissions
               SET status = 'under_review',
                   appeal_reasoning = ?,
                   appealed_at = ?
             WHERE content_id = ?
            """,
            (reasoning, timestamp, content_id),
        )
    _append_log(
        {
            "content_id": content_id,
            "creator_id": sub["creator_id"],
            "timestamp": timestamp,
            "event": "appealed",
            # carry the ORIGINAL classification so a reviewer sees it in context
            "attribution": sub["attribution"],
            "confidence": sub["confidence"],
            "llm_score": sub["llm_score"],
            "stylometric_score": sub["stylometric_score"],
            "status": "under_review",
            "appeal_reasoning": reasoning,
        }
    )
    return get_submission(content_id)


def _append_log(entry: dict):
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO audit_log
                (content_id, creator_id, timestamp, event, attribution,
                 confidence, llm_score, stylometric_score, status, appeal_reasoning)
            VALUES (:content_id, :creator_id, :timestamp, :event, :attribution,
                    :confidence, :llm_score, :stylometric_score, :status,
                    :appeal_reasoning)
            """,
            entry,
        )


def get_log(limit: int = 20):
    """Return the most recent audit-log entries, newest first."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    entries = []
    for row in rows:
        entry = dict(row)
        entry.pop("id", None)
        entries.append(entry)
    return entries
