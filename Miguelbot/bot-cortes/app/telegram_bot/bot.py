"""Bot do Telegram: envia os cortes prontos e aceita comandos.

Comandos: /start /gravar /parar /status /cortes /enviar /config /autorizar /ajuda
Segurança: só responde aos chats listados em TELEGRAM_CHAT_ID (.env).
"""
from __future__ import annotations

import html
import json
import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ..ai import llm
from ..ai.scorer import NOMES_CATEGORIA
from ..core import db
from ..core.config import EDITABLE, cfg
from ..core.events import bus
from .api import TelegramAPI, TelegramError

if TYPE_CHECKING:
    from ..capture.manager import CaptureManager
    from ..pipeline import Pipeline

log = logging.getLogger("telegram")

COMMANDS = [
    ("start", "Iniciar o bot"),
    ("gravar", "Iniciar a captura: /gravar canal1 canal2"),
    ("parar", "Encerrar a captura (/parar canal para só um)"),
    ("status", "Consultar o funcionamento"),
    ("cortes", "Consultar os cortes produzidos"),
    ("enviar", "Reenviar um corte: /enviar 12"),
    ("config", "Ver/alterar preferências"),
    ("autorizar", "Autorizar um streamer: /autorizar canal"),
    ("sincronia", "Ajustar voz x imagem: /sincronia canal 150"),
    ("layout", "Layout do vídeo: /layout canal auto"),
    ("refazer", "Editar de novo um corte: /refazer 44"),
    ("aovivo", "Quem está ao vivo agora"),
    ("monitorar", "Receber aviso de live: /monitorar canal"),
    ("ajuda", "Lista de comandos"),
]

ALIASES = {
    "duracao": "cortes.duracoes_ativas", "duracoes": "cortes.duracoes_ativas",
    "nota": "ia.nota_minima", "idioma": "legendas.traduzir_para", "auto": "telegram.envio_automatico",
    "streamers": "streamers_autorizados", "modelo": "ia.modelo_llm", "llm": "ia.usar_llm",
    "legendas": "legendas.ativo", "zoom": "cortes.zoom", "silencios": "cortes.remover_silencios",
    "limite": "ia.max_cortes_por_hora", "qualidade": "captura.qualidade", "chat": "chat.ativo",
    "maiusculas": "legendas.maiusculas", "whisper": "transcricao.modelo", "fala": "transcricao.idioma",
    "aviso": "monitor.ativo", "gravarauto": "monitor.gravar_automaticamente",
}


def fmt_time(seconds: float) -> str:
    seconds = int(seconds)
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def caption(clip: dict, sess: dict) -> str:
    e = html.escape
    sig = json.loads(clip.get("signals") or "{}")
    cat = NOMES_CATEGORIA.get(clip.get("category") or "outro", "Destaque")
    dur = clip.get("duration_real") or (clip["end_s"] - clip["start_s"])
    tag = "".join(ch for ch in sess["channel"] if ch.isalnum())
    lines = [
        f"🎬 <b>{e(clip.get('title') or cat)}</b>",
        f"👤 Streamer: <b>{e(sess['channel'])}</b>",
        f"⏱ Duração: {dur:.0f}s  ·  🕒 aos {fmt_time(clip['peak_s'])} da live",
        f"⭐ Nota: <b>{clip['score']:.0f}/100</b>  ·  {e(cat)}",
        f"📌 <b>Motivo:</b> {e(clip.get('reason') or '')}",
    ]
    if clip.get("description"):
        lines.append(f"📝 {e(clip['description'])}")
    if sig.get("fonte") == "heuristica":
        lines.append("<i>(avaliado sem LLM)</i>")
    lines.append(f"\n#cortes #twitch #{e(tag)}  ·  corte #{clip['id']}")
    return "\n".join(lines)


class TelegramBot:
    def __init__(self, capture: "CaptureManager", pipeline: "Pipeline", monitor=None) -> None:
        self.capture = capture
        self.pipeline = pipeline
        self.monitor = monitor
        self.token = cfg.secret("TELEGRAM_BOT_TOKEN")
        self.api = TelegramAPI(self.token) if self.token else None
        self.allowed = {c.strip() for c in cfg.secret("TELEGRAM_CHAT_ID").split(",") if c.strip()}
        self._stop = threading.Event()
        self._send_wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self.ok = False
        self.username = ""
        bus.subscribe("corte_pronto", lambda *_: self._send_wake.set())
        bus.subscribe("gravacao_estado", self._on_state)
        bus.subscribe("gravacao_erro", self._on_error)
        bus.subscribe("sessao_processada", self._on_session_done)
        bus.subscribe("live_online", self._on_live)
        bus.subscribe("live_gravar_auto", self._on_live_auto)

    # ------------------------------------------------------------ ciclo
    def start(self) -> None:
        if not self.api:
            log.warning("TELEGRAM_BOT_TOKEN não configurado no .env — bot do Telegram desligado")
            return
        try:
            me = self.api.get_me()
            self.username = me.get("username", "")
            self.api.set_commands(COMMANDS)
            self.ok = True
            log.info("Bot do Telegram conectado: @%s", self.username)
        except TelegramError as e:
            log.error("Não consegui conectar ao Telegram: %s", e)
            return
        if not self.allowed:
            log.warning("TELEGRAM_CHAT_ID vazio: mande /start para @%s e copie o número que ele responder "
                        "para o .env", self.username)
        for target, name in ((self._poll_loop, "telegram-comandos"), (self._send_loop, "telegram-envio")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._send_wake.set()

    def notify(self, text: str) -> None:
        """Envia em segundo plano: quem publicou o evento (ex.: o gravador) não fica esperando o Telegram."""
        if not (self.api and self.ok):
            return
        threading.Thread(target=self._notify_now, args=(text,), daemon=True).start()

    def _notify_now(self, text: str) -> None:
        for chat in self.allowed:
            try:
                self.api.send_message(chat, text)
            except TelegramError as e:
                log.warning("Falha ao notificar: %s", e)

    # ------------------------------------------------------------ envio
    def _send_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if cfg.get("telegram.envio_automatico", True) and self.allowed:
                    while self._send_next():
                        pass
            except Exception:
                log.exception("Erro no envio de cortes")
            self._send_wake.wait(15)
            self._send_wake.clear()

    def _send_next(self) -> bool:
        clip = db.q1("SELECT * FROM clips WHERE status='pronto' AND sent_at IS NULL ORDER BY id LIMIT 1")
        if not clip:
            return False
        return self.send_clip(clip["id"])

    def send_clip(self, clip_id: int, chats: set[str] | None = None) -> bool:
        targets = chats or self.allowed
        if not self.api or not targets:
            return False
        clip = db.q1("SELECT * FROM clips WHERE id=?", clip_id)
        if not clip or not clip.get("path") or clip["status"] not in ("pronto", "enviado"):
            return False
        path = Path(clip["path"])
        if not path.exists() or path.name.endswith(".tmp.mp4"):  # só arquivos finalizados
            db.update("clips", clip_id, status="erro", error="arquivo final não encontrado")
            return False
        sess = db.q1("SELECT * FROM sessions WHERE id=?", clip["session_id"]) or {"channel": "?"}
        markup = None
        if cfg.get("telegram.botoes_avaliacao", True):
            markup = {"inline_keyboard": [[{"text": "✅ Aprovar", "callback_data": f"ok:{clip_id}"},
                                           {"text": "❌ Descartar", "callback_data": f"no:{clip_id}"}]]}
        w, h = (1080, 1920)
        msg_id = None
        for chat in targets:
            try:
                res = self.api.send_video(chat, path, caption(clip, sess),  # type: ignore[union-attr]
                                          int(round(clip.get("duration_real") or 0)), w, h,
                                          path.with_suffix(".jpg"), markup)
                msg_id = res.get("message_id")
            except TelegramError as e:
                log.error("Falha ao enviar o corte %s: %s", clip_id, e)
                if "too big" in str(e).lower() or "413" in str(e):
                    db.update("clips", clip_id, status="erro", error=f"Telegram: {e}")
                    return True
                return False
        db.update("clips", clip_id, status="enviado", sent_at=time.time(), telegram_msg_id=msg_id)
        log.info("Corte %s enviado ao Telegram", clip_id)
        bus.publish("corte_enviado", clip_id=clip_id)
        return True

    # ------------------------------------------------------------ comandos
    def _poll_loop(self) -> None:
        offset = None
        while not self._stop.is_set():
            try:
                updates = self.api.get_updates(offset)  # type: ignore[union-attr]
            except TelegramError as e:
                log.warning("Telegram indisponível (%s); tentando de novo", e)
                self._stop.wait(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    if "callback_query" in u:
                        self._on_callback(u["callback_query"])
                    elif "message" in u:
                        self._on_message(u["message"])
                except Exception:
                    log.exception("Erro ao tratar mensagem do Telegram")

    def _authorized(self, chat_id: int) -> bool:
        return str(chat_id) in self.allowed

    def _reply(self, chat_id: int, text: str) -> None:
        try:
            self.api.send_message(chat_id, text)  # type: ignore[union-attr]
        except TelegramError as e:
            log.warning("Falha ao responder: %s", e)

    def _on_message(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd[1:].split("@")[0].lower()
        arg = arg.strip()
        if not self._authorized(chat_id):
            if cmd == "start":
                self._reply(chat_id, f"👋 Seu chat_id é <code>{chat_id}</code>.\n"
                                     "Coloque este número em <b>TELEGRAM_CHAT_ID</b> no arquivo .env "
                                     "e reinicie o programa.")
                log.warning("Pedido de acesso do chat %s (adicione em TELEGRAM_CHAT_ID se for você)", chat_id)
            return
        handler = getattr(self, f"cmd_{cmd}", None)
        if not handler:
            self._reply(chat_id, "Comando desconhecido. Veja /ajuda")
            return
        try:
            self._reply(chat_id, handler(arg))
        except (ValueError, PermissionError, RuntimeError, KeyError) as e:
            self._reply(chat_id, f"⚠️ {html.escape(str(e))}")

    def _on_callback(self, cb: dict) -> None:
        chat_id = cb.get("message", {}).get("chat", {}).get("id")
        if not self._authorized(chat_id):
            return
        action, _, cid = (cb.get("data") or "").partition(":")
        msg_id = cb.get("message", {}).get("message_id")
        if action in ("rec", "ign", "aut"):
            self._live_button(cb["id"], chat_id, msg_id, action, cid)
            return
        if not cid.isdigit():
            return
        clip_id = int(cid)
        fb = "aprovado" if action == "ok" else "descartado"
        db.update("clips", clip_id, feedback=fb)
        self.api.answer_callback(cb["id"], "Aprovado ✅" if fb == "aprovado" else "Descartado ❌")  # type: ignore[union-attr]
        label = "✅ Aprovado" if fb == "aprovado" else "❌ Descartado"
        self.api.edit_markup(chat_id, cb["message"]["message_id"],  # type: ignore[union-attr]
                             {"inline_keyboard": [[{"text": label, "callback_data": "noop:0"}]]})
        bus.publish("corte_avaliado", clip_id=clip_id, avaliacao=fb)

    # ---- comandos individuais (retornam o texto da resposta)
    def cmd_start(self, _arg: str) -> str:
        return ("🤖 <b>Bot de cortes ativo!</b>\n\n" + self.cmd_ajuda("") +
                f"\n\nPainel: http://{cfg.get('painel.host', '127.0.0.1')}:{cfg.get('painel.porta', 8765)}")

    def cmd_ajuda(self, _arg: str) -> str:
        return "\n".join(f"/{c} — {d}" for c, d in COMMANDS) + \
            "\n\nExemplos de /config:\n/config duracao 30,60\n/config nota 70\n/config auto não"

    def cmd_gravar(self, arg: str) -> str:
        if not arg:
            allowed = ", ".join(cfg.get("streamers_autorizados") or []) or "(nenhum)"
            return (f"Use: /gravar nomedocanal\nVários de uma vez: /gravar canal1 canal2\n"
                    f"Autorizados: {html.escape(allowed)}")
        out = []
        for ch in arg.replace(",", " ").split():
            try:
                st = self.capture.start(ch)
                out.append(f"⏺ Monitorando <b>{html.escape(st['canal'])}</b> (sessão {st['sessao']}).")
            except (ValueError, PermissionError, RuntimeError) as e:
                out.append(f"⚠️ {html.escape(ch)}: {html.escape(str(e))}")
        ativos = [r.channel for r in self.capture.active()]
        if len(ativos) > 1:
            out.append(f"Gravando agora: {html.escape(', '.join(ativos))}")
        out.append("Se a live estiver offline, começo a gravar assim que ela abrir.")
        return "\n".join(out)

    def cmd_parar(self, arg: str) -> str:
        canal = arg.strip() or None
        st = self.capture.stop(canal)
        partes = [f"{html.escape(p['canal'])} ({fmt_time(p.get('tempo_gravado_s', 0))})" for p in st["parados"]]
        resto = [g["canal"] for g in st.get("gravacoes", [])]
        msg = f"⏹ Gravação encerrada: {', '.join(partes)}. Os últimos trechos ainda serão analisados."
        if resto:
            msg += f"\nContinuam gravando: {html.escape(', '.join(resto))}"
        elif not canal and len(st["parados"]) > 1:
            msg += "\nPara parar só um canal: /parar nomedocanal"
        return msg

    def cmd_status(self, _arg: str) -> str:
        st = self.capture.status()
        lines = ["📊 <b>Status</b>"]
        nomes = {"gravando": "🔴 gravando", "aguardando": "🟡 aguardando a live", "iniciando": "⏳ iniciando"}
        for g in st.get("gravacoes", []):
            c = counts(g["sessao"])
            lines.append(f"\n<b>{html.escape(g['canal'])}</b> — {nomes.get(g['estado'], g['estado'])}")
            lines.append(f"Gravado: {fmt_time(g['tempo_gravado_s'])} · chat: "
                         f"{'ok' if g['chat_conectado'] else 'desconectado'} ({g['mensagens_chat']} msgs)")
            lines.append(f"Momentos: {c['momentos']} · prontos: {c['prontos']} · enviados: {c['enviados']}")
            if g.get("titulo"):
                lines.append(f"Live: {html.escape(g['titulo'])}")
        if not st.get("ativo"):
            lines.append("Nenhuma gravação ativa.")
        lines.append(f"\nProcessamento: {self.pipeline.current}")
        ls = llm.status()
        lines.append(f"IA (Ollama): {'✅ ' + ls['modelo'] if ls['ok'] else '⚠️ ' + html.escape(ls['mensagem'])}")
        t = self.pipeline.transcriber
        if t.model_name:
            lines.append(f"Whisper: {t.model_name} ({t.device})")
        return "\n".join(lines)

    def cmd_cortes(self, _arg: str) -> str:
        rows = db.q("SELECT c.*, s.channel FROM clips c JOIN sessions s ON s.id=c.session_id "
                    "WHERE c.status IN ('pronto','enviado','renderizando','candidato','erro') "
                    "ORDER BY c.id DESC LIMIT 12")
        if not rows:
            return "Nenhum corte produzido ainda."
        icon = {"pronto": "🟢", "enviado": "📤", "renderizando": "⚙️", "candidato": "⏳", "erro": "⚠️"}
        out = ["🎞 <b>Últimos cortes</b>"]
        for r in rows:
            fb = {"aprovado": " ✅", "descartado": " ❌"}.get(r.get("feedback") or "", "")
            out.append(f"{icon.get(r['status'], '•')} #{r['id']} {html.escape(r['channel'])} · "
                       f"{r['target_s']}s · nota {r['score']:.0f} · "
                       f"{html.escape((r.get('title') or '')[:40])}{fb}")
        out.append("\nReenviar: /enviar &lt;número&gt;")
        return "\n".join(out)

    def cmd_enviar(self, arg: str) -> str:
        if not arg.isdigit():
            return "Use: /enviar 12"
        ok = self.send_clip(int(arg))
        return "Enviado ✅" if ok else "Esse corte não está pronto (veja /cortes)."

    def cmd_autorizar(self, arg: str) -> str:
        if not arg:
            return "Use: /autorizar nomedocanal (somente streamers que permitiram cortes)"
        cur = list(cfg.get("streamers_autorizados") or [])
        ch = arg.lower().lstrip("@")
        if ch not in cur:
            cur.append(ch)
            cfg.set("streamers_autorizados", cur)
        return f"✅ {html.escape(ch)} autorizado. Agora: /gravar {html.escape(ch)}"

    def cmd_sincronia(self, arg: str) -> str:
        parts = arg.split()
        if not parts:
            return ("Use: /sincronia canal 150\n"
                    "Número positivo = atrasa a voz (quando a voz sai ANTES da boca).\n"
                    "Negativo = adianta a voz (quando a voz sai DEPOIS da boca).\n"
                    "Depois teste com /refazer número_do_corte")
        # "/sincronia 150" sem canal = canal que está sendo gravado agora
        if len(parts) == 1 and parts[0].lstrip("-").replace("ms", "").isdigit():
            ativos = [r.channel for r in self.capture.active()]
            if not ativos:
                return "Nenhuma gravação ativa. Use: /sincronia canal 150"
            if len(ativos) > 1:
                return f"Gravando mais de um canal ({', '.join(ativos)}). Use: /sincronia canal 150"
            parts = [ativos[0], parts[0]]
        canal = parts[0].lower().lstrip("@")
        if not cfg.is_authorized(canal):
            lista = ", ".join(cfg.get("streamers_autorizados") or []) or "(nenhum)"
            return (f"⚠️ Não conheço o canal '{html.escape(canal)}' — confira a grafia.\n"
                    f"Autorizados: {html.escape(lista)}")
        if len(parts) == 1:
            ms = cfg.streamer(canal).get("atraso_audio_ms") or 0
            return f"Sincronia de {html.escape(canal)}: {ms} ms"
        try:
            ms = max(-2000, min(2000, int(parts[1].replace("ms", ""))))
        except ValueError:
            return "O valor precisa ser um número em milissegundos. Ex.: /sincronia canal 150"
        cfg.set_streamer(canal, atraso_audio_ms=ms)
        return (f"✅ Sincronia de <b>{html.escape(canal)}</b>: voz {'atrasada' if ms > 0 else 'adiantada'} "
                f"{abs(ms)} ms nos próximos cortes.\nPara testar num corte que já saiu: /refazer número")

    def cmd_layout(self, arg: str) -> str:
        nomes = {"auto": "Automático (jogando → webcam em cima + jogo; conversando → rosto)",
                 "facecam_game": "Webcam em cima + jogo embaixo", "center_crop": "Recorte central (rosto)",
                 "fit_blur": "Tela inteira + fundo desfocado"}
        parts = arg.split()
        if not parts:
            return "Use: /layout canal auto\nOpções: " + ", ".join(nomes)
        canal = parts[0].lower().lstrip("@")
        if not cfg.is_authorized(canal):
            return f"⚠️ Não conheço o canal '{html.escape(canal)}' — confira a grafia."
        st = cfg.streamer(canal)
        if len(parts) == 1:
            cam = "marcada ✅" if st.get("cam") else "não marcada ⚠️ (marque no painel → Layout do vídeo)"
            return f"<b>{html.escape(canal)}</b>: {nomes.get(st.get('layout'), st.get('layout'))}\nWebcam: {cam}"
        lay = parts[1].lower()
        if lay not in nomes:
            return "Opções: " + ", ".join(nomes)
        cfg.set_streamer(canal, layout=lay)
        aviso = ""
        if lay in ("auto", "facecam_game") and not st.get("cam"):
            aviso = ("\n⚠️ Falta marcar onde fica a webcam: abra o painel → Layout do vídeo, carregue a "
                     "prévia e arraste sobre a câmera. Até lá, as partes de jogo saem com a tela inteira.")
        return f"✅ {html.escape(canal)}: {nomes[lay]}{aviso}"

    def cmd_refazer(self, arg: str) -> str:
        if not arg.strip().lstrip("#").isdigit():
            return "Use: /refazer 44 (o número aparece no fim da mensagem do corte)"
        cid = requeue_clip(int(arg.strip().lstrip("#")))
        return f"🔁 Corte #{arg.strip().lstrip('#')} vai ser editado de novo (novo número: #{cid}). Chega aqui em instantes."

    def cmd_config(self, arg: str) -> str:
        if not arg:
            lines = ["⚙️ <b>Preferências</b> (altere com /config chave valor)"]
            inv = {v: k for k, v in ALIASES.items()}
            for key in EDITABLE:
                short = inv.get(key, key)
                lines.append(f"<code>{short}</code> = {html.escape(str(cfg.get(key)))}")
            return "\n".join(lines)
        key, _, value = arg.partition(" ")
        key = ALIASES.get(key.lower(), key)
        if key not in EDITABLE:
            raise KeyError(f"Ajuste '{key}' não existe. Envie /config para ver a lista.")
        if not value.strip():
            return f"{key} = {cfg.get(key)}"
        v = cfg.set(key, value.strip())
        return f"✅ {html.escape(key)} = {html.escape(str(v))}"

    # ------------------------------------------------------------ aviso de live
    @staticmethod
    def _num(n: int) -> str:
        return f"{n:,}".replace(",", ".")

    def _live_markup(self, canal: str, autorizado: bool) -> dict:
        if autorizado:
            return {"inline_keyboard": [[{"text": "⏺ Gravar", "callback_data": f"rec:{canal}"},
                                         {"text": "Ignorar", "callback_data": f"ign:{canal}"}]]}
        return {"inline_keyboard": [[{"text": "✅ Autorizar e gravar", "callback_data": f"aut:{canal}"},
                                     {"text": "Ignorar", "callback_data": f"ign:{canal}"}]]}

    def _live_text(self, ev: dict) -> str:
        e = html.escape
        lines = [f"🔴 <b>{e(ev['nome'])}</b> está ao vivo!",
                 f"👥 {self._num(ev['espectadores'])} espectadores" + (f"  ·  🎮 {e(ev['jogo'])}" if ev["jogo"] else "")]
        if ev.get("titulo"):
            lines.append(f"📝 {e(ev['titulo'][:200])}")
        if any(r.channel == ev["canal"] for r in self.capture.active()):
            lines.append("⏺ <i>Já estou gravando este canal.</i>")
        elif not ev.get("autorizado"):
            lines.append("<i>Este canal não está na lista de autorizados — só grave com permissão do streamer.</i>")
        return "\n".join(lines)

    def _on_live(self, _n: str, ev: dict) -> None:
        if not (self.api and self.ok):
            return
        gravando = any(r.channel == ev["canal"] for r in self.capture.active())
        auto = ev["canal"] in [str(c).lower() for c in (cfg.get("monitor.gravar_automaticamente") or [])]
        markup = None if (gravando or (auto and ev.get("autorizado"))) else \
            self._live_markup(ev["canal"], bool(ev.get("autorizado")))
        for chat in self.allowed:
            try:
                self.api.send_message(chat, self._live_text(ev), markup)
            except TelegramError as e:
                log.warning("Falha ao avisar live: %s", e)

    def _on_live_auto(self, _n: str, ev: dict) -> None:
        canal = ev["canal"]
        if any(r.channel == canal for r in self.capture.active()):
            return
        try:
            self.capture.start(canal)
            self.notify(f"⏺ Gravação automática de <b>{html.escape(canal)}</b> iniciada.")
        except (ValueError, PermissionError, RuntimeError) as e:
            self.notify(f"⚠️ Não consegui gravar {html.escape(canal)} automaticamente: {html.escape(str(e))}")

    def _live_button(self, cb_id: str, chat_id: int, msg_id: int, action: str, canal: str) -> None:
        assert self.api
        if action == "ign":
            self.api.answer_callback(cb_id, "Ok, ignorado")
            self.api.edit_markup(chat_id, msg_id, {"inline_keyboard": [[{"text": "Ignorado", "callback_data": "noop:0"}]]})
            return
        if action == "aut":
            cur = list(cfg.get("streamers_autorizados") or [])
            if canal not in cur:
                cfg.set("streamers_autorizados", cur + [canal])
        try:
            self.capture.start(canal)
            self.api.answer_callback(cb_id, f"Gravando {canal}")
            self.api.edit_markup(chat_id, msg_id, {"inline_keyboard": [[{"text": "⏺ Gravando", "callback_data": "noop:0"}]]})
        except (ValueError, PermissionError, RuntimeError) as e:
            self.api.answer_callback(cb_id, str(e)[:190])
            self._reply(chat_id, f"⚠️ {html.escape(str(e))}")

    def cmd_aovivo(self, _arg: str) -> str:
        if not self.monitor or not self.monitor.configured:
            return ("Para ver quem está ao vivo, coloque <b>TWITCH_CLIENT_ID</b> e <b>TWITCH_CLIENT_SECRET</b> "
                    "no arquivo .env (app grátis em dev.twitch.tv/console) e reinicie o bot.")
        try:
            self.monitor.poll()
        except Exception as e:
            return f"⚠️ Não consegui consultar a Twitch: {html.escape(str(e))}"
        live = self.monitor.status()["ao_vivo"]
        mon = self.monitor.status()["monitorados"]
        if not live:
            return f"Nenhum dos {len(mon)} canais monitorados está ao vivo agora.\nMonitorados: {html.escape(', '.join(mon))}"
        for ev in live:
            for chat in self.allowed:
                gravando = any(r.channel == ev["canal"] for r in self.capture.active())
                self.api.send_message(chat, self._live_text(ev),  # type: ignore[union-attr]
                                      None if gravando else self._live_markup(ev["canal"], ev["autorizado"]))
        return f"{len(live)} de {len(mon)} canais monitorados estão ao vivo."

    def cmd_monitorar(self, arg: str) -> str:
        extras = [str(c).lower() for c in (cfg.get("monitor.canais_extras") or [])]
        if not arg:
            from ..capture.live_monitor import watched_channels
            return ("👀 Recebo aviso de live de: " + html.escape(", ".join(watched_channels()) or "(ninguém)") +
                    "\nOs autorizados entram automaticamente. Para acompanhar outro canal: /monitorar canal"
                    "\nPara parar: /monitorar -canal\nGravar sozinho quando abrir: /config gravarauto canal1,canal2")
        for raw in arg.replace(",", " ").split():
            remove = raw.startswith("-")
            canal = raw.lstrip("-").lower().lstrip("@")
            if remove and canal in extras:
                extras.remove(canal)
            elif not remove and canal not in extras:
                extras.append(canal)
        cfg.set("monitor.canais_extras", extras)
        if self.monitor:
            self.monitor.check_now()
        return "✅ Canais extras monitorados: " + html.escape(", ".join(extras) or "(nenhum)")

    # ------------------------------------------------------------ eventos
    def _on_state(self, _n: str, ev: dict) -> None:
        if ev.get("estado") == "gravando":
            self.notify(f"🔴 Live de <b>{html.escape(ev.get('canal', ''))}</b> no ar — gravando.")
        elif ev.get("estado") == "aguardando":
            self.notify(f"🟡 <b>{html.escape(ev.get('canal', ''))}</b>: transmissão caiu ou está offline; "
                        "aguardando voltar…")

    def _on_error(self, _n: str, ev: dict) -> None:
        self.notify(f"⚠️ Erro na gravação: {html.escape(str(ev.get('erro', ''))[:500])}")

    def _on_session_done(self, _n: str, ev: dict) -> None:
        sid = ev.get("session_id")
        c = counts(sid)
        self.notify(f"✅ Sessão {sid} processada: {c['momentos']} momentos identificados, "
                    f"{c['prontos'] + c['enviados']} cortes produzidos.")


def counts(session_id: int | None) -> dict:
    if not session_id:
        return {"momentos": 0, "prontos": 0, "enviados": 0, "analisados": 0}
    r = db.q1("""SELECT
        COUNT(DISTINCT CASE WHEN status NOT IN ('abaixo_nota','duplicado') THEN group_id END) AS momentos,
        COUNT(DISTINCT group_id) AS analisados,
        SUM(status='pronto') AS prontos, SUM(status='enviado') AS enviados
        FROM clips WHERE session_id=?""", session_id) or {}
    return {k: int(r.get(k) or 0) for k in ("momentos", "prontos", "enviados", "analisados")}


def requeue_clip(clip_id: int) -> int:
    """Cria uma cópia do corte para ser renderizado de novo com os ajustes atuais."""
    c = db.q1("SELECT * FROM clips WHERE id=?", clip_id)
    if not c:
        raise ValueError(f"Corte #{clip_id} não existe")
    segs = db.q("SELECT path FROM segments WHERE session_id=? AND start_s < ? AND start_s + duration_s > ?",
                c["session_id"], c["end_s"], c["start_s"])
    if not segs or not all(Path(s["path"]).exists() for s in segs):
        raise ValueError("A gravação original deste corte já foi apagada (fica guardada por 24 h)")
    keep = {k: c[k] for k in ("session_id", "group_id", "peak_s", "start_s", "end_s", "target_s", "score",
                              "signals", "category", "reason", "description", "title", "transcript")}
    return db.insert("clips", **keep, status="candidato", created_at=time.time())
