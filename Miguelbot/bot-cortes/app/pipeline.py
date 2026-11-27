"""Worker do pipeline: transcreve → analisa → renderiza, um passo pesado por vez.

Roda numa thread. Usa a fila persistente do banco, então pode ser
interrompido e retomado a qualquer momento sem perder trabalho.
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from pathlib import Path

from .ai import analyzer
from .core import db, paths
from .core.config import cfg
from .core.events import bus
from .editing import render
from .processing import media
from .processing.transcribe import Transcriber, offset_transcript

log = logging.getLogger("pipeline")


class Pipeline:
    def __init__(self, transcriber: Transcriber | None = None) -> None:
        self.transcriber = transcriber or Transcriber()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.current = "ocioso"
        self._render_attempts: dict[int, int] = {}
        self._last_cleanup = 0.0
        bus.subscribe("segmento_gravado", lambda *_: self._wake.set())
        bus.subscribe("gravacao_finalizada", lambda *_: self._wake.set())

    # ------------------------------------------------------------ ciclo
    def start(self) -> None:
        self.recover()
        self._thread = threading.Thread(target=self._loop, name="pipeline", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=10)

    def recover(self) -> None:
        """Itens que estavam no meio do processamento quando o programa caiu."""
        n1 = db.q1("SELECT COUNT(*) AS n FROM segments WHERE status IN ('processando','analisando')")["n"]  # type: ignore[index]
        db.ex("UPDATE segments SET status='gravado' WHERE status='processando'")
        db.ex("UPDATE segments SET status='transcrito' WHERE status='analisando'")
        db.ex("UPDATE clips SET status='candidato' WHERE status='renderizando'")
        for w in paths.CLIPS.glob("*/_work_*"):
            shutil.rmtree(w, ignore_errors=True)
        if n1:
            log.info("Pipeline retomado após interrupção")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                did = self.step()
            except Exception:
                log.exception("Erro inesperado no pipeline")
                did = False
            if time.time() - self._last_cleanup > 1800:
                self._last_cleanup = time.time()
                try:
                    cleanup_old_sessions()
                except Exception:
                    log.exception("Erro na limpeza de arquivos")
            if not did:
                self.current = "ocioso"
                self._wake.wait(5)
                self._wake.clear()

    def step(self) -> bool:
        """Executa uma tarefa. Retorna False se não havia nada para fazer."""
        return self._analyze_one() or self._render_one() or self._transcribe_one()

    # ------------------------------------------------------------ etapas
    def _transcribe_one(self) -> bool:
        seg = db.claim("segments", "gravado", "processando", order="session_id, idx")
        if not seg:
            return False
        self.current = f"transcrevendo segmento {seg['idx']:05d}"
        sess = db.q1("SELECT * FROM sessions WHERE id=?", seg["session_id"]) or {}
        work = Path(sess.get("dir", paths.DATA)) / "work"
        t0 = time.time()
        try:
            wav, feats = media.analyze_segment(Path(seg["path"]), work, seg["duration_s"])
        except Exception as e:
            log.error("Segmento %05d ilegível: %s", seg["idx"], e)
            db.update("segments", seg["id"], status="erro", error=str(e)[:500])
            return True
        transcript = {"language": None, "segments": []}
        try:
            fixed = cfg.get("transcricao.idioma", "auto")
            lang = fixed if fixed and fixed != "auto" else sess.get("language")
            if wav.exists():
                tr = self.transcriber.transcribe(wav, lang)
                transcript = offset_transcript(tr, seg["start_s"])
                if not sess.get("language") and tr.get("language") and tr.get("segments") and \
                        (tr.get("language_prob", 1) >= 0.6 or fixed != "auto"):
                    db.update("sessions", seg["session_id"], language=tr["language"])
                    log.info("Idioma da live detectado: %s", tr["language"])
        except Exception as e:
            log.error("Falha na transcrição do segmento %05d: %s", seg["idx"], e)
            transcript["erro"] = str(e)[:300]
        db.update("segments", seg["id"], status="transcrito", features=json.dumps(feats),
                  transcript=json.dumps(transcript, ensure_ascii=False))
        wav.unlink(missing_ok=True)
        log.info("Segmento %05d processado em %.0fs (%d frases)", seg["idx"], time.time() - t0,
                 len(transcript["segments"]))
        bus.publish("segmento_processado", session_id=seg["session_id"], idx=seg["idx"])
        return True

    def _analyze_one(self) -> bool:
        # analisa o segmento N quando o N+1 já foi processado (contexto depois do pico)
        # ou quando a sessão terminou e não há mais nada a caminho
        rows = db.q("""
            SELECT s.* FROM segments s JOIN sessions ss ON ss.id = s.session_id
            WHERE s.status='transcrito' AND (
                EXISTS (SELECT 1 FROM segments n WHERE n.session_id=s.session_id AND n.idx > s.idx
                        AND n.status IN ('transcrito','analisando','analisado','erro'))
                OR (ss.status='finalizada' AND NOT EXISTS (
                        SELECT 1 FROM segments p WHERE p.session_id=s.session_id
                        AND p.status IN ('gravado','processando')))
            ) ORDER BY s.session_id, s.idx LIMIT 1""")
        if not rows:
            return False
        seg = db.claim("segments", "transcrito", "analisando", "id=?", rows[0]["id"])
        if not seg:
            return True
        self.current = f"analisando segmento {seg['idx']:05d}"
        try:
            analyzer.analyze(seg["session_id"], seg)
            db.update("segments", seg["id"], status="analisado")
        except Exception as e:
            log.exception("Falha ao analisar o segmento %05d", seg["idx"])
            db.update("segments", seg["id"], status="analisado", error=f"análise: {e}"[:500])
        self._check_session_done(seg["session_id"])
        return True

    def _render_one(self) -> bool:
        clip = db.claim("clips", "candidato", "renderizando", order="score DESC, id")
        if not clip:
            return False
        self.current = f"editando corte {clip['id']} ({clip['target_s']}s)"
        try:
            render.render(clip["id"])
        except Exception as e:
            n = self._render_attempts.get(clip["id"], 0) + 1
            self._render_attempts[clip["id"]] = n
            if n < 2:
                log.warning("Falha ao renderizar o corte %s (%s); tentando de novo", clip["id"], e)
                db.update("clips", clip["id"], status="candidato", error=str(e)[:800])
            else:
                log.error("Corte %s falhou: %s", clip["id"], e)
                db.update("clips", clip["id"], status="erro", error=str(e)[:800])
                bus.publish("corte_erro", clip_id=clip["id"], erro=str(e)[:300])
        self._check_session_done(clip["session_id"])
        return True

    def _check_session_done(self, session_id: int) -> None:
        s = db.q1("SELECT status FROM sessions WHERE id=?", session_id)
        if not s or s["status"] != "finalizada":
            return
        pending = db.q1("""SELECT
            (SELECT COUNT(*) FROM segments WHERE session_id=? AND status NOT IN ('analisado','erro')) +
            (SELECT COUNT(*) FROM clips WHERE session_id=? AND status IN ('candidato','renderizando')) AS n""",
                        session_id, session_id)
        if pending and pending["n"] == 0 and not db.get_setting(f"done:{session_id}"):
            db.set_setting(f"done:{session_id}", True)
            n = db.q1("SELECT COUNT(*) AS n FROM clips WHERE session_id=? AND status IN ('pronto','enviado')",
                      session_id)
            log.info("Sessão %s totalmente processada (%s cortes)", session_id, n["n"] if n else 0)
            bus.publish("sessao_processada", session_id=session_id, cortes=n["n"] if n else 0)


def cleanup_old_sessions() -> None:
    """Apaga os vídeos brutos de sessões finalizadas e processadas há mais de N horas."""
    hours = float(cfg.get("armazenamento.manter_segmentos_horas", 24))
    if hours <= 0:
        return
    limit = time.time() - hours * 3600
    for s in db.q("SELECT * FROM sessions WHERE status='finalizada' AND ended_at < ?", limit):
        if not db.get_setting(f"done:{s['id']}") or db.get_setting(f"cleaned:{s['id']}"):
            continue
        freed = 0
        for f in Path(s["dir"]).glob("seg_*.ts"):
            freed += f.stat().st_size
            f.unlink(missing_ok=True)
        shutil.rmtree(Path(s["dir"]) / "work", ignore_errors=True)
        db.set_setting(f"cleaned:{s['id']}", True)
        log.info("Arquivos brutos da sessão %s apagados (%.1f GB liberados)", s["id"], freed / 1e9)
