"""Banco SQLite: guarda sessões, segmentos, chat, cortes e ajustes.

Cada etapa do pipeline grava o estado do item aqui. Assim, se o programa
cair, ao reiniciar ele continua exatamente de onde parou.

Estados de um segmento:  gravado → transcrevendo → transcrito → analisado
Estados de um corte:     candidato → renderizando → pronto → enviado
                         (ou descartado / erro / rejeitado)
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    channel     TEXT NOT NULL,
    mode        TEXT NOT NULL,
    status      TEXT NOT NULL,           -- gravando | aguardando | finalizada | interrompida
    started_at  REAL NOT NULL,
    ended_at    REAL,
    language    TEXT,
    dir         TEXT NOT NULL,
    stream_title TEXT,
    source_w    INTEGER,
    source_h    INTEGER
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL,
    wall_start  REAL NOT NULL,           -- hora real em que esta gravação começou
    offset_s    REAL NOT NULL,           -- posição na linha do tempo da sessão
    first_index INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL,
    run_id      INTEGER,
    idx         INTEGER NOT NULL,
    path        TEXT NOT NULL,
    start_s     REAL NOT NULL,
    duration_s  REAL NOT NULL,
    status      TEXT NOT NULL,
    features    TEXT,
    transcript  TEXT,
    error       TEXT,
    created_at  REAL NOT NULL,
    UNIQUE(session_id, idx)
);
CREATE TABLE IF NOT EXISTS chat (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL,
    wall_ts     REAL NOT NULL,
    t           REAL NOT NULL,           -- segundo na linha do tempo da sessão
    user        TEXT,
    text        TEXT
);
CREATE INDEX IF NOT EXISTS chat_session_t ON chat(session_id, t);
CREATE TABLE IF NOT EXISTS clips (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL,
    group_id    TEXT NOT NULL,           -- mesmo momento, durações diferentes
    peak_s      REAL NOT NULL,
    start_s     REAL NOT NULL,
    end_s       REAL NOT NULL,
    target_s    INTEGER NOT NULL,
    score       REAL NOT NULL,
    signals     TEXT,
    category    TEXT,
    reason      TEXT,
    description TEXT,
    title       TEXT,
    transcript  TEXT,
    status      TEXT NOT NULL,
    path        TEXT,
    duration_real REAL,
    size_bytes  INTEGER,
    error       TEXT,
    created_at  REAL NOT NULL,
    sent_at     REAL,
    telegram_msg_id INTEGER,
    feedback    TEXT
);
CREATE TABLE IF NOT EXISTS categories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL,
    t           REAL NOT NULL,           -- a partir de que segundo da sessão vale
    wall        REAL NOT NULL,
    category    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_local = threading.local()
_db_path: Path = paths.DB_FILE
_init_lock = threading.Lock()
_initialized: set[str] = set()


def configure(db_path: Path) -> None:
    """Troca o arquivo do banco (usado nos testes)."""
    global _db_path
    _db_path = Path(db_path)
    _local.__dict__.clear()


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None or getattr(_local, "path", None) != str(_db_path):
        _db_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(_db_path, timeout=30, isolation_level=None,
                            check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=ON")
        with _init_lock:
            if str(_db_path) not in _initialized:
                c.executescript(SCHEMA)
                _initialized.add(str(_db_path))
        _local.conn = c
        _local.path = str(_db_path)
    return c


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise


def q(sql: str, *args: Any) -> list[dict]:
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def q1(sql: str, *args: Any) -> dict | None:
    r = conn().execute(sql, args).fetchone()
    return dict(r) if r else None


def ex(sql: str, *args: Any) -> int:
    cur = conn().execute(sql, args)
    return cur.lastrowid


def insert(table: str, **values: Any) -> int:
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    return ex(f"INSERT INTO {table} ({cols}) VALUES ({marks})", *values.values())


def update(table: str, row_id: int, **values: Any) -> None:
    sets = ", ".join(f"{k}=?" for k in values)
    ex(f"UPDATE {table} SET {sets} WHERE id=?", *values.values(), row_id)


def claim(table: str, from_status: str, to_status: str, where: str = "1=1",
          *args: Any, order: str = "id") -> dict | None:
    """Pega atomicamente o próximo item num estado e muda para outro (fila)."""
    with tx() as c:
        r = c.execute(f"SELECT * FROM {table} WHERE status=? AND {where} ORDER BY {order} LIMIT 1",
                      (from_status, *args)).fetchone()
        if not r:
            return None
        c.execute(f"UPDATE {table} SET status=? WHERE id=?", (to_status, r["id"]))
        d = dict(r)
        d["status"] = to_status
        return d


# ---------------------------------------------------------------- ajustes
def get_setting(key: str, default: Any = None) -> Any:
    r = q1("SELECT value FROM settings WHERE key=?", key)
    return json.loads(r["value"]) if r else default


def set_setting(key: str, value: Any) -> None:
    ex("INSERT INTO settings(key, value) VALUES(?, ?) "
       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, json.dumps(value))


def all_settings() -> dict[str, Any]:
    return {r["key"]: json.loads(r["value"]) for r in q("SELECT key, value FROM settings")}


def now() -> float:
    return time.time()
