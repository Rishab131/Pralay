"""
Media vault (spec #23). Files live on disk under MEDIA_DIR; the DB stores
only metadata + relationships to facts - never raw bytes in SQLite.
"""

import hashlib
import sqlite3
import time
import uuid
from pathlib import Path

from pralay.config.settings import MEDIA_DIR


def save_asset(data: bytes, ext: str = "png") -> Path:
    digest = hashlib.sha256(data).hexdigest()[:16]
    filename = f"{digest}.{ext.lstrip('.')}"
    path = MEDIA_DIR / filename
    if not path.exists():
        path.write_bytes(data)
    return path


def register_media(conn: sqlite3.Connection, path: Path, media_type: str) -> str:
    media_id = str(uuid.uuid4())
    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    conn.execute(
        "INSERT INTO media (id, path, hash, media_type, created_at) VALUES (?, ?, ?, ?, ?)",
        (media_id, str(path), file_hash, media_type, time.time()),
    )
    conn.commit()
    return media_id


def link_media_to_fact(conn: sqlite3.Connection, media_id: str, fact_id: str):
    conn.execute(
        "INSERT OR IGNORE INTO media_relationships (media_id, fact_id) VALUES (?, ?)",
        (media_id, fact_id),
    )
    conn.commit()


def load_asset(path: str | Path) -> bytes:
    return Path(path).read_bytes()
