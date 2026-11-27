"""Controle da captura: iniciar, parar, status e recuperação ao reiniciar."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path

from ..core import db, paths
from ..core.config import cfg
from ..core.events import bus
from .chat import ChatReader
from .recorder import Recorder

log = logging.getLogger("captura.gerente")


class CaptureManager:
    """Controla várias gravações ao mesmo tempo (uma por canal)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.recorders: dict[str, Recorder] = {}
        self.chats: dict[str, ChatReader] = {}
        bus.subscribe("gravacao_finalizada", self._on_finished)

    # compatibilidade: "a" gravação (a primeira ativa)
    @property
    def recorder(self) -> Recorder | None:
        act = self.active()
        return act[0] if act else None

    def active(self) -> list[Recorder]:
        return [r for r in self.recorders.values() if r.alive]

    # ------------------------------------------------------------ API
    def start(self, channel: str, mode: str | None = None) -> dict:
        channel = channel.strip().lower().lstrip("@")
        if "twitch.tv/" in channel:
            channel = channel.split("twitch.tv/", 1)[1].split("/")[0].split("?")[0]
        mode = mode or cfg.get("captura.modo", "streamlink")
        if not channel and mode == "streamlink":
            raise ValueError("Informe o canal. Ex.: /gravar nomedocanal")
        if channel and not cfg.is_authorized(channel):
            atuais = ", ".join(cfg.get("streamers_autorizados") or []) or "(lista vazia)"
            raise PermissionError(
                f"O canal '{channel}' não está em streamers_autorizados. Autorizados agora: {atuais}. "
                f"Use /autorizar {channel} no Telegram ou adicione no painel.")
        key = channel or "tela"
        with self._lock:
            rec = self.recorders.get(key)
            if rec and rec.alive:
                raise RuntimeError(f"O canal {key} já está sendo gravado.")
            if mode != "streamlink" and any(r.mode != "streamlink" for r in self.active()):
                raise RuntimeError("Só dá para ter uma captura de TELA por vez.")
            limit = int(cfg.get("captura.max_simultaneas", 3))
            if len(self.active()) >= limit:
                raise RuntimeError(f"Limite de {limit} gravações ao mesmo tempo atingido "
                                   f"(captura.max_simultaneas). Pare uma antes.")
            sid = self._create_session(key, mode)
            self._attach(sid)
        return self.channel_status(key)

    def resume(self, session_id: int) -> None:
        with self._lock:
            self._attach(session_id)

    def stop(self, channel: str | None = None) -> dict:
        """Para um canal; sem canal, para todas as gravações."""
        act = self.active()
        if channel:
            channel = channel.strip().lower().lstrip("@")
            act = [r for r in act if r.channel == channel]
            if not act:
                raise RuntimeError(f"O canal {channel} não está sendo gravado.")
        if not act:
            raise RuntimeError("Nenhuma gravação ativa")
        stopped = []
        for rec in act:
            log.info("Parando gravação de %s...", rec.channel)
            rec.stop()
            chat = self.chats.get(rec.channel)
            if chat:
                chat.stop()
            stopped.append(self.channel_status(rec.channel))
        return {"parados": stopped, **self.status()}

    def channel_status(self, channel: str) -> dict:
        rec = self.recorders.get(channel)
        if not rec:
            return {"ativo": False, "estado": "parado", "canal": channel}
        chat = self.chats.get(channel)
        sess = db.q1("SELECT * FROM sessions WHERE id=?", rec.session_id) or {}
        segs = db.q1("SELECT COUNT(*) AS n, COALESCE(SUM(duration_s),0) AS d FROM segments "
                     "WHERE session_id=?", rec.session_id) or {"n": 0, "d": 0}
        return {
            "ativo": rec.alive,
            "estado": rec.state if rec.alive else "finalizada",
            "canal": rec.channel,
            "modo": rec.mode,
            "sessao": rec.session_id,
            "titulo": sess.get("stream_title"),
            "inicio": sess.get("started_at"),
            "gravando_desde": rec.recording_since,
            "segmentos": segs["n"],
            "tempo_gravado_s": round(float(segs["d"]), 1),
            "chat_conectado": bool(chat and chat.connected),
            "mensagens_chat": chat.count if chat else 0,
            "erro": rec.last_error,
        }

    def status(self) -> dict:
        """Resumo geral + lista de gravações ativas."""
        grav = [self.channel_status(r.channel) for r in self.active()]
        if not grav:
            return {"ativo": False, "estado": "parado", "gravacoes": []}
        estado = "gravando" if any(g["estado"] == "gravando" for g in grav) else grav[0]["estado"]
        return {
            "ativo": True, "estado": estado, "gravacoes": grav,
            "canal": ", ".join(g["canal"] for g in grav),
            "sessao": grav[0]["sessao"], "sessoes": [g["sessao"] for g in grav],
            "titulo": grav[0]["titulo"] if len(grav) == 1 else None,
            "segmentos": sum(g["segmentos"] for g in grav),
            "tempo_gravado_s": max(g["tempo_gravado_s"] for g in grav),
            "chat_conectado": all(g["chat_conectado"] for g in grav if g["modo"] == "streamlink"),
            "mensagens_chat": sum(g["mensagens_chat"] for g in grav),
            "erro": "; ".join(f"{g['canal']}: {g['erro']}" for g in grav if g["erro"]),
        }

    # ------------------------------------------------------------ interno
    def _create_session(self, channel: str, mode: str) -> int:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        sid = db.insert("sessions", channel=channel, mode=mode, status="iniciando",
                        started_at=time.time(), dir="")
        d = paths.SESSIONS / f"{sid:04d}_{channel}_{stamp}"
        d.mkdir(parents=True, exist_ok=True)
        db.update("sessions", sid, dir=str(d))
        bus.publish("sessao_criada", session_id=sid, canal=channel)
        return sid

    def _attach(self, sid: int) -> None:
        rec = Recorder(sid)
        self.recorders[rec.channel] = rec
        self.chats.pop(rec.channel, None)
        if rec.mode == "streamlink" and cfg.get("chat.ativo", True):
            chat = ChatReader(sid, rec.channel, lambda wall, r=rec: self._timeline(r, wall))
            self.chats[rec.channel] = chat
            chat.start()
        rec.start()
        if rec.mode == "streamlink":
            threading.Thread(target=self._monitor_meta, args=(rec,), name=f"meta-{rec.channel}",
                             daemon=True).start()
        log.info("Gravação iniciada: sessão %s, canal %s, modo %s", sid, rec.channel, rec.mode)

    def _timeline(self, rec: Recorder, wall: float) -> float | None:
        run = rec.current_run
        if not run or rec.state != "gravando":
            return None
        delay = float(cfg.get("chat.atraso_reacao", 4))
        return max(0.0, run["offset_s"] + (wall - run["wall_start"]) - delay)

    def _on_finished(self, _name: str, ev: dict) -> None:
        for chat in list(self.chats.values()):
            if chat.session_id == ev.get("session_id"):
                chat.stop()

    @staticmethod
    def fetch_meta(channel: str) -> dict:
        """Título e categoria (jogo) da live via ``streamlink --json``."""
        import json
        import subprocess
        import sys
        from ..core.ffmpeg_utils import popen_kwargs
        try:
            r = subprocess.run([sys.executable, "-m", "streamlink", "--json",
                                f"https://www.twitch.tv/{channel}"],
                               capture_output=True, timeout=40, **popen_kwargs())
            return json.loads(r.stdout or b"{}").get("metadata") or {}
        except Exception:
            return {}

    def _monitor_meta(self, rec: Recorder) -> None:
        """A cada 2 min anota a categoria da live (jogo ou Just Chatting) na linha do tempo."""
        last = None
        row = db.q1("SELECT category FROM categories WHERE session_id=? ORDER BY t DESC, id DESC LIMIT 1",
                    rec.session_id)
        if row:
            last = row["category"]
        time.sleep(3)
        while rec.alive:
            meta = self.fetch_meta(rec.channel)
            if meta.get("title"):
                db.update("sessions", rec.session_id, stream_title=str(meta["title"])[:200])
            cat = (meta.get("category") or "").strip()
            if cat and cat != last:
                t = self._timeline(rec, time.time())
                if t is None:
                    from . import segments
                    t = segments.session_end_s(rec.session_id)
                db.insert("categories", session_id=rec.session_id, t=max(0.0, t), wall=time.time(), category=cat)
                log.info("%s: categoria da live agora é '%s'", rec.channel, cat)
                bus.publish("categoria", canal=rec.channel, categoria=cat)
                last = cat
            for _ in range(120):
                if not rec.alive:
                    break
                time.sleep(1)

    # ------------------------------------------------------------ recuperação
    def recover_on_startup(self) -> None:
        """Sessões que estavam gravando quando o programa caiu."""
        stuck = db.q("SELECT * FROM sessions WHERE status IN ('iniciando','gravando','aguardando')")
        for s in stuck:
            d = Path(s["dir"])
            log.warning("Sessão %s (%s) foi interrompida inesperadamente; recuperando arquivos",
                        s["id"], s["channel"])
            from . import segments
            run = db.q1("SELECT * FROM runs WHERE session_id=? ORDER BY id DESC LIMIT 1", s["id"])
            if run and d.exists():
                segments.poll_csv(s["id"], run, d)
                segments.recover_orphans(s["id"], run, d)
            recent = time.time() - (run["wall_start"] if run else s["started_at"]) < 6 * 3600
            if recent and s["mode"] == "streamlink" and cfg.get("captura.retomar_automaticamente", True) \
                    and not (s["channel"] in self.recorders and self.recorders[s["channel"]].alive):
                log.info("Retomando a gravação de %s na mesma sessão", s["channel"])
                self.resume(s["id"])
            else:
                db.update("sessions", s["id"], status="finalizada", ended_at=time.time())
