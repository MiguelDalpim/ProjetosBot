"""Caminhos padrão do projeto (todos relativos à pasta raiz)."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(os.environ.get("CORTES_ROOT", Path(__file__).resolve().parents[2]))
CONFIG_FILE = ROOT / "config" / "settings.yaml"
ENV_FILE = ROOT / ".env"
DATA = ROOT / "data"
SESSIONS = DATA / "sessions"
CLIPS = DATA / "clips"
DB_FILE = DATA / "cortes.sqlite"
LOGS = ROOT / "logs"
STATIC = Path(__file__).resolve().parents[1] / "dashboard" / "static"


def ensure_dirs() -> None:
    for p in (DATA, SESSIONS, CLIPS, LOGS):
        p.mkdir(parents=True, exist_ok=True)
