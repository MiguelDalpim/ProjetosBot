"""Registro dos segmentos de gravação no banco.

O FFmpeg grava a live em arquivos de N segundos (``seg_00000.ts``...) e
escreve uma lista CSV (``run_<id>.csv``) com início/fim de cada arquivo
concluído. Este módulo lê essa lista e registra os segmentos prontos. Se a
gravação morrer de repente, ``recover_orphans`` registra os arquivos que
ficaram fora da lista (o formato .ts continua legível mesmo cortado).
"""
from __future__ import annotations

import csv
import logging
from pathlib import Path

from ..core import db, ffmpeg_utils
from ..core.events import bus

log = logging.getLogger("captura.segmentos")

MIN_SEGMENT_S = 3.0


def segment_args(session_dir: Path, run_id: int, first_index: int, seg_time: int) -> list[str]:
    """Parâmetros do muxer de segmentos do FFmpeg."""
    return [
        "-f", "segment",
        "-segment_time", str(seg_time),
        "-segment_format", "mpegts",
        "-segment_list", str(session_dir / f"run_{run_id}.csv"),
        "-segment_list_type", "csv",
        "-segment_start_number", str(first_index),
        "-reset_timestamps", "1",
        str(session_dir / "seg_%05d.ts"),
    ]


def session_end_s(session_id: int) -> float:
    r = db.q1("SELECT MAX(start_s + duration_s) AS e FROM segments WHERE session_id=?", session_id)
    return float(r["e"] or 0.0) if r else 0.0


def next_index(session_id: int, session_dir: Path) -> int:
    r = db.q1("SELECT MAX(idx) AS m FROM segments WHERE session_id=?", session_id)
    idx = (r["m"] + 1) if r and r["m"] is not None else 0
    # também considera arquivos no disco (gravação anterior que caiu)
    for f in session_dir.glob("seg_*.ts"):
        try:
            idx = max(idx, int(f.stem.split("_")[1]) + 1)
        except (IndexError, ValueError):
            pass
    return idx


def _register(session_id: int, run: dict, idx: int, path: Path, start: float, dur: float,
              session_dir: Path) -> bool:
    if dur < MIN_SEGMENT_S:
        return False
    if db.q1("SELECT id FROM segments WHERE session_id=? AND idx=?", session_id, idx):
        return False
    seg_id = db.insert("segments", session_id=session_id, run_id=run["id"], idx=idx,
                       path=str(path), start_s=run["offset_s"] + start, duration_s=dur,
                       status="gravado", created_at=db.now())
    if idx == run["first_index"]:
        _fill_source_size(session_id, path)
    log.info("Segmento %05d registrado (%.0fs, início %.0fs)", idx, dur, run["offset_s"] + start)
    bus.publish("segmento_gravado", session_id=session_id, segment_id=seg_id, idx=idx)
    return True


def _fill_source_size(session_id: int, path: Path) -> None:
    s = db.q1("SELECT source_w FROM sessions WHERE id=?", session_id)
    if s and s["source_w"]:
        return
    try:
        info = ffmpeg_utils.media_info(path)
        db.update("sessions", session_id, source_w=info["width"], source_h=info["height"])
    except Exception as e:
        log.warning("Não consegui ler a resolução de %s: %s", path, e)


def poll_csv(session_id: int, run: dict, session_dir: Path) -> int:
    """Lê a lista CSV da gravação e registra segmentos novos. Retorna quantos."""
    csv_path = session_dir / f"run_{run['id']}.csv"
    if not csv_path.exists():
        return 0
    new = 0
    try:
        with csv_path.open(newline="", encoding="utf-8", errors="replace") as fh:
            for row in csv.reader(fh):
                if len(row) < 3:
                    continue
                name, start, end = row[0], float(row[1]), float(row[2])
                path = session_dir / Path(name).name
                try:
                    idx = int(path.stem.split("_")[1])
                except (IndexError, ValueError):
                    continue
                if _register(session_id, run, idx, path, start, end - start, session_dir):
                    new += 1
    except (OSError, ValueError) as e:
        log.debug("Lista de segmentos ainda incompleta: %s", e)
    return new


def recover_orphans(session_id: int, run: dict, session_dir: Path) -> int:
    """Registra arquivos .ts que o FFmpeg não chegou a listar (queda/fechamento brusco)."""
    known = {r["idx"] for r in db.q("SELECT idx FROM segments WHERE session_id=?", session_id)}
    recovered = 0
    files = sorted(session_dir.glob("seg_*.ts"))
    for f in files:
        try:
            idx = int(f.stem.split("_")[1])
        except (IndexError, ValueError):
            continue
        if idx in known or idx < run["first_index"]:
            continue
        try:
            dur = ffmpeg_utils.media_info(f)["duration"]
        except Exception as e:
            log.warning("Segmento %s ilegível, ignorado: %s", f.name, e)
            continue
        start = session_end_s(session_id) - run["offset_s"]
        if _register(session_id, run, idx, f, max(0.0, start), dur, session_dir):
            recovered += 1
            log.warning("Segmento %s recuperado após interrupção", f.name)
    return recovered
