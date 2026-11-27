import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Projeto isolado numa pasta temporária (banco, dados e config próprios)."""
    from app.core import db, paths
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "settings.yaml", tmp_path / "config" / "settings.yaml")
    rels = {n: getattr(paths, n).relative_to(paths.ROOT)
            for n in ("CONFIG_FILE", "DATA", "SESSIONS", "CLIPS", "DB_FILE", "LOGS")}
    monkeypatch.setattr(paths, "ROOT", tmp_path)
    for name, rel in rels.items():
        monkeypatch.setattr(paths, name, tmp_path / rel)
    paths.ensure_dirs()
    db.configure(paths.DB_FILE)
    from app.core.config import cfg
    cfg.reload()
    cfg.set("ia.usar_llm", False)        # testes não dependem do Ollama
    yield tmp_path
