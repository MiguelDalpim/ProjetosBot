"""Encontra os melhores momentos de um segmento e cria os cortes candidatos."""
from __future__ import annotations

import json
import logging
import math
import uuid

import numpy as np

from ..core import db
from ..core.config import cfg
from ..core.events import bus
from . import boundaries, dedup, scorer, signals

log = logging.getLogger("ia.analise")

MIN_COMBINED = 0.22   # pico mínimo dos sinais "baratos" para chamar a avaliação


def _window_text(transcript: list[dict], a: float, b: float) -> str:
    return " ".join(s["text"] for s in transcript if s["end"] > a and s["start"] < b).strip()


def _sig_at(sc: dict, i: int, radius: int = 6) -> dict:
    lo, hi = max(0, i - radius), i + radius + 1
    return {k: float(np.max(sc[k][lo:hi])) for k in ("audio", "chat", "fala", "visual")}


def analyze(session_id: int, seg: dict) -> int:
    """Analisa o intervalo do segmento ``seg``. Retorna quantos momentos viraram corte."""
    sess = db.q1("SELECT * FROM sessions WHERE id=?", session_id)
    if not sess:
        return 0
    tl = signals.build(session_id)
    sc = signals.scores(tl)
    has_chat = bool(sc["has_chat"][0])
    w = signals.weights(has_chat, cfg.get("ia.pesos", {}) or {})
    combined = (w["audio"] * sc["audio"] + w["chat"] * sc["chat"] + w["fala"] * sc["fala"]
                + w["visual"] * sc["visual"])
    # normaliza pelo peso dos sinais que entram aqui (a fala real vem do LLM depois)
    combined = combined / max(1e-6, sum(w.values()))

    t_from, t_to = seg["start_s"], seg["start_s"] + seg["duration_s"]
    media_end = tl.time(tl.n - 1)
    t_to = min(t_to, media_end - 2.0)   # bordas do arquivo geram picos falsos
    peaks = signals.find_peaks(combined, t_from, t_to,
                               float(cfg.get("ia.distancia_minima_s", 25)),
                               int(cfg.get("ia.max_candidatos_por_segmento", 4)), MIN_COMBINED)
    log.info("Segmento %05d: %d picos candidatos (chat %s)", seg["idx"], len(peaks),
             "ativo" if has_chat else "sem dados")
    nota_min = float(cfg.get("ia.nota_minima", 60))
    active = [int(x) for x in (cfg.get("cortes.duracoes_ativas") or [45])]
    primary = active[0]

    existing = db.q("SELECT * FROM clips WHERE session_id=? AND status NOT IN "
                    "('abaixo_nota','duplicado')", session_id)
    hours = max(1.0, media_end / 3600)
    limit = int(math.ceil(hours * int(cfg.get("ia.max_cortes_por_hora", 12))))
    groups_done = len({c["group_id"] for c in existing})

    made = 0
    for i in peaks:
        peak = tl.time(i)
        sig = _sig_at(sc, i)
        ctx = [(round(s["start"] - peak, 1), s["text"]) for s in tl.transcript
               if s["end"] > peak - 60 and s["start"] < peak + 30]
        chat_rows = db.q("SELECT user, text FROM chat WHERE session_id=? AND t BETWEEN ? AND ? "
                         "ORDER BY t LIMIT 60", session_id, peak - 8, peak + 15)
        chat_lines = [f"{r['user']}: {r['text']}" for r in chat_rows]
        ev = scorer.evaluate(ctx, chat_lines, sig, sess["channel"], sess["language"])

        fala = ev["nota"] / 100.0
        final = 100 * (w["audio"] * sig["audio"] + w["chat"] * sig["chat"]
                       + w["visual"] * sig["visual"] + w["fala"] * fala)
        final = round(min(100.0, final), 1)
        group = uuid.uuid4().hex[:10]
        base = {"session_id": session_id, "group_id": group, "peak_s": round(peak, 2),
                "score": final, "signals": json.dumps({**{k: round(v, 3) for k, v in sig.items()},
                                                       "llm": ev["nota"], "fonte": ev["fonte"]}),
                "category": ev["categoria"], "reason": ev["motivo"], "description": ev["descricao"],
                "title": ev["titulo"], "created_at": db.now()}

        rows = []
        for target in active:
            s, e = boundaries.choose(peak, target, tl.transcript, media_end,
                                     ev.get("inicio"), ev.get("fim"))
            rows.append({**base, "start_s": s, "end_s": e, "target_s": target,
                         "transcript": _window_text(tl.transcript, s, e)})
        main = next(r for r in rows if r["target_s"] == primary)

        if final < nota_min:
            db.insert("clips", **{**main, "status": "abaixo_nota"})
            log.info("  %.0fs: nota %.0f < %.0f (%s) — ignorado", peak, final, nota_min, ev["categoria"])
            continue
        if dedup.is_duplicate(main, existing):
            db.insert("clips", **{**main, "status": "duplicado"})
            log.info("  %.0fs: parecido com um corte já feito — ignorado", peak)
            continue
        if groups_done >= limit:
            db.insert("clips", **{**main, "status": "abaixo_nota",
                                  "error": "limite de cortes por hora"})
            log.info("  %.0fs: limite de cortes por hora atingido", peak)
            continue
        for r in rows:
            cid = db.insert("clips", **{**r, "status": "candidato"})
            existing.append({**r, "id": cid})
        groups_done += 1
        made += 1
        log.info("  %.0fs: ✔ nota %.0f — %s — %s", peak, final, ev["categoria"], ev["motivo"])
        bus.publish("momento_identificado", session_id=session_id, group_id=group,
                    nota=final, categoria=ev["categoria"], motivo=ev["motivo"])
    return made
