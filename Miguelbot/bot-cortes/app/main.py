"""Ponto de entrada: junta todos os módulos e sobe o painel.

    python -m app                       inicia tudo (painel + bot + pipeline)
    python -m app processar video.mp4 --canal nome   processa um vídeo já gravado (VOD)
    python -m app verificar             confere se tudo está instalado
    python -m app dispositivos          lista dispositivos de áudio (modo captura de tela)
"""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

from .core import db, ffmpeg_utils, paths
from .core.config import cfg
from .core.logging_setup import setup_logging

log = logging.getLogger("main")


class App:
    def __init__(self) -> None:
        from .capture.live_monitor import LiveMonitor
        from .capture.manager import CaptureManager
        from .pipeline import Pipeline
        from .telegram_bot.bot import TelegramBot
        self.capture = CaptureManager()
        self.pipeline = Pipeline()
        self.monitor = LiveMonitor()
        self.telegram = TelegramBot(self.capture, self.pipeline, self.monitor)

    def start(self) -> None:
        self.pipeline.start()
        self.telegram.start()
        self.capture.recover_on_startup()
        self.monitor.start()
        threading.Thread(target=self._warmup, daemon=True).start()

    def _warmup(self) -> None:
        from .ai import llm
        llm.available(force=True)
        try:
            ffmpeg_utils.best_h264_encoder(cfg.get("edicao.encoder", "auto"))
        except Exception as e:
            log.error("FFmpeg: %s", e)

    def shutdown(self) -> None:
        log.info("Encerrando…")
        if self.capture.active():
            try:
                self.capture.stop()          # para todas as gravações
            except Exception:
                pass
        self.monitor.stop()
        self.telegram.stop()
        self.pipeline.stop()


def run_server(open_browser: bool = True) -> None:
    import uvicorn

    from .dashboard.server import build
    app = App()
    app.start()
    host, port = cfg.get("painel.host", "127.0.0.1"), int(cfg.get("painel.porta", 8765))
    web = build(app)
    url = f"http://{host}:{port}"
    log.info("Painel disponível em %s", url)
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    server = uvicorn.Server(uvicorn.Config(web, host=host, port=port, log_level="warning"))
    try:
        server.run()
    finally:
        app.shutdown()


def import_video(file: Path, channel: str) -> int:
    """Cria uma sessão a partir de um vídeo já gravado (para testar sem live)."""
    from .capture import segments
    channel = channel.lower()
    if not cfg.is_authorized(channel):
        raise SystemExit(f"'{channel}' não está em streamers_autorizados (config/settings.yaml)")
    if not file.exists():
        raise SystemExit(f"Arquivo não encontrado: {file}")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    sid = db.insert("sessions", channel=channel, mode="arquivo", status="importando",
                    started_at=time.time(), dir="")
    d = paths.SESSIONS / f"{sid:04d}_{channel}_{stamp}"
    d.mkdir(parents=True, exist_ok=True)
    db.update("sessions", sid, dir=str(d), stream_title=file.name)
    run_id = db.insert("runs", session_id=sid, wall_start=time.time(), offset_s=0, first_index=0)
    run = db.q1("SELECT * FROM runs WHERE id=?", run_id)
    log.info("Dividindo %s em segmentos…", file.name)
    ffmpeg_utils.run(["-i", str(file), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                      *segments.segment_args(d, run_id, 0, int(cfg.get("captura.duracao_segmento", 300)))],
                     timeout=7200)
    n = segments.poll_csv(sid, run, d)  # type: ignore[arg-type]
    db.update("sessions", sid, status="finalizada", ended_at=time.time())
    log.info("Sessão %s criada com %d segmentos; processamento começa agora", sid, n)
    return sid


def check() -> int:
    ok = True

    def line(good: bool, name: str, detail: str = "") -> None:
        nonlocal ok
        ok &= good or name.startswith("(opcional)")
        print(f"  {'✔' if good else '✘'} {name}" + (f" — {detail}" if detail else ""))

    print("\nVerificando o ambiente:\n")
    try:
        line(True, "FFmpeg", ffmpeg_utils.ffmpeg_bin())
        enc = ffmpeg_utils.best_h264_encoder("auto")
        line(True, "Encoder de vídeo", enc + (" (GPU)" if enc != "libx264" else " (CPU)"))
        line("ass" in ffmpeg_utils.run(["-filters"]).stdout.decode(), "FFmpeg com legendas (libass)")
    except Exception as e:
        line(False, "FFmpeg", str(e))
    r = subprocess.run([sys.executable, "-m", "streamlink", "--version"], capture_output=True)
    line(r.returncode == 0, "Streamlink", (r.stdout or r.stderr).decode().strip()[:60])
    try:
        import faster_whisper  # noqa: F401
        from .processing.transcribe import cuda_available
        cuda = cuda_available()
        line(True, "faster-whisper", "GPU NVIDIA disponível" if cuda else "vai rodar na CPU")
    except ImportError as e:
        line(False, "faster-whisper", str(e))
    from .ai import llm
    st = llm.status()
    line(st["ok"], "Ollama + modelo " + st["modelo"], st["mensagem"])
    line(bool(cfg.secret("TELEGRAM_BOT_TOKEN")), "TELEGRAM_BOT_TOKEN no .env")
    line(bool(cfg.secret("TWITCH_CLIENT_ID") and cfg.secret("TWITCH_CLIENT_SECRET")),
         "(opcional) TWITCH_CLIENT_ID/SECRET no .env — aviso de live")
    line(bool(cfg.secret("TELEGRAM_CHAT_ID")), "TELEGRAM_CHAT_ID no .env",
         "" if cfg.secret("TELEGRAM_CHAT_ID") else "inicie o programa e mande /start ao bot para descobrir")
    allowed = cfg.get("streamers_autorizados") or []
    line(bool(allowed) and allowed != ["exemplo_streamer"], "Streamers autorizados", ", ".join(allowed))
    print("\nTudo certo!\n" if ok else "\nCorrija os itens marcados com ✘.\n")
    return 0 if ok else 1


def list_devices() -> None:
    if sys.platform != "win32":
        print("Disponível apenas no Windows.")
        return
    r = subprocess.run([ffmpeg_utils.ffmpeg_bin(), "-hide_banner", "-list_devices", "true", "-f", "dshow",
                        "-i", "dummy"], capture_output=True)
    out = r.stderr.decode("utf-8", "replace")
    print("Dispositivos de áudio (use o nome entre aspas em captura.tela.dispositivo_audio):\n")
    for l in out.splitlines():
        if "(audio)" in l:
            print("  " + l.split("]", 1)[-1].strip())
    print("\nSe não aparecer “Mixagem estéreo”, ative em Configurações de Som → Gravação, ou instale "
          "o 'virtual-audio-capturer' (screen-capture-recorder).")


def bot_running() -> bool:
    """O painel responde? Então o bot está aberto."""
    import socket
    host, port = cfg.get("painel.host", "127.0.0.1"), int(cfg.get("painel.porta", 8765))
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((host, port)) == 0


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def cleanup(clips: bool, recordings: bool) -> int:
    """Apaga cortes salvos e/ou gravações brutas. O histórico no banco é mantido."""
    import shutil
    if bot_running():
        print("\nO bot está aberto. Feche a janela do bot antes de limpar.\n")
        return 1
    freed = 0
    if clips:
        n = 0
        for d in paths.CLIPS.glob("*"):
            if d.is_dir():
                freed += _size(d)
                n += sum(1 for _ in d.glob("*.mp4"))
                shutil.rmtree(d, ignore_errors=True)
        db.ex("UPDATE clips SET status='apagado', path=NULL WHERE status IN "
              "('pronto','enviado','erro','candidato','renderizando')")
        print(f"  {n} cortes apagados")
    if recordings:
        n = 0
        for s in db.q("SELECT * FROM sessions WHERE status IN ('finalizada','interrompida')"):
            d = Path(s["dir"])
            if d.exists():
                freed += _size(d)
                shutil.rmtree(d, ignore_errors=True)
                n += 1
            db.set_setting(f"cleaned:{s['id']}", True)
            db.ex("UPDATE segments SET status='analisado' WHERE session_id=? AND status NOT IN "
                  "('analisado','erro')", s["id"])
        # cortes que dependiam dessas gravações e ainda não foram editados não têm mais origem
        db.ex("UPDATE clips SET status='erro', error='gravação original apagada' WHERE status IN "
              "('candidato','renderizando') AND session_id IN (SELECT id FROM sessions WHERE "
              "status IN ('finalizada','interrompida'))")
        for f in paths.DATA.glob("preview_*.jpg"):
            f.unlink(missing_ok=True)
        print(f"  {n} gravações apagadas")
    print(f"\n  Espaço liberado: {freed / 1e9:.2f} GB\n")
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m app", description="Bot de cortes automáticos")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("iniciar")
    pp = sub.add_parser("processar")
    pp.add_argument("arquivo", type=Path)
    pp.add_argument("--canal", required=True)
    sub.add_parser("verificar")
    sub.add_parser("dispositivos")
    pl = sub.add_parser("limpar")
    pl.add_argument("--cortes", action="store_true")
    pl.add_argument("--gravacoes", action="store_true")
    p.add_argument("--sem-navegador", action="store_true")
    a = p.parse_args(argv)

    setup_logging()
    paths.ensure_dirs()
    if a.cmd == "verificar":
        raise SystemExit(check())
    if a.cmd == "limpar":
        raise SystemExit(cleanup(a.cortes, a.gravacoes))
    if a.cmd == "dispositivos":
        list_devices()
        return
    if a.cmd == "processar":
        import_video(a.arquivo, a.canal)
    run_server(open_browser=not a.sem_navegador)
