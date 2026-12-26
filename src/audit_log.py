"""Who analysed or exported what, and when. Kept beside the classification history."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def _connect(history_path: Path) -> sqlite3.Connection:
    # Its own file: the classification history beside it is a text log.
    path = Path(history_path).with_name("audit.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.execute("CREATE TABLE IF NOT EXISTS audit (at TEXT, user TEXT, action TEXT, item TEXT, fingerprint TEXT)")
    return db


def record(path: Path, user: str, action: str, item: str = "", fingerprint: str = "") -> None:
    with closing(_connect(path)) as db, db:
        db.execute("INSERT INTO audit VALUES (?, ?, ?, ?, ?)",
                   (datetime.now(timezone.utc).isoformat(timespec="seconds"), user, action, item[:300], fingerprint))


def entries(path: Path, limit: int = 200) -> list[dict]:
    with closing(_connect(path)) as db:
        rows = db.execute("SELECT at, user, action, item, fingerprint FROM audit ORDER BY rowid DESC LIMIT ?", (limit,))
        return [dict(zip(("at", "user", "action", "item", "fingerprint"), row)) for row in rows]
