"""Gravação da live (Streamlink) ou da tela (FFmpeg), em segmentos.

Um ``Recorder`` roda numa thread própria:
  * abre o processo de gravação;
  * registra cada segmento concluído no banco;
  * se a live cair, tenta reconectar; se ela não voltar dentro do tempo
    configurado, encerra a sessão;
  * ao parar, fecha o FFmpeg com calma para o último arquivo ficar íntegro.
"""
from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..core import db, ffmpeg_utils
from ..core.config import cfg
from ..core.events import bus
from . import segments

log = logging.getLogger("captura")


class Recorder:
    def __init__(self, session_id: int) -> None:
        self.session_id = session_id
        s = db.q1("SELECT * FROM sessions WHERE id=?", session_id)
        assert s, "sessão inexistente"
        self.channel: str = s["channel"]
        self.mode: str = s["mode"]
        self.dir = Path(s["dir"])
        self.dir.mkdir(parents=True, exist_ok=True)
        self._stop = threading.Event()
        self._procs: list[subprocess.Popen] = []
        self._thread: threading.Thread | None = None
        self.current_run: dict | None = None
        self.state = "iniciando"           # iniciando | gravando | aguardando | finalizada | erro
        self.last_data = 0.0
        self.recording_since: float | None = None
        self.last_error = ""

    # ------------------------------------------------------------ controle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name=f"gravador-{self.channel}", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 20) -> None:
        self._stop.set()
        self._terminate()
        if self._thread:
            self._thread.join(timeout=wait)

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ------------------------------------------------------------ comandos
    def _ffmpeg_out(self, run: dict) -> list[str]:
        seg_time = int(cfg.get("captura.duracao_segmento", 300))
        return segments.segment_args(self.dir, run["id"], run["first_index"], seg_time)

    def _streamlink_cmd(self) -> list[str]:
        quality = cfg.get("captura.qualidade", "best")
        cmd = [sys.executable, "-m", "streamlink", "--stdout", "--loglevel", "warning",
               "--retry-open", "3", "--stream-segment-threads", "2", "--hls-live-edge", "3"]
        token = cfg.secret("TWITCH_OAUTH_TOKEN")
        if token:  # opcional: inscrito/Turbo → menos anúncios e acesso a lives só para inscritos
            cmd.append(f"--twitch-api-header=Authorization=OAuth {token}")
        cmd += [f"https://www.twitch.tv/{self.channel}", quality]
        return cmd

    def _latest_file_growing(self, since: float) -> bool:
        files = list(self.dir.glob("seg_*.ts"))
        if not files:
            return False
        newest = max(files, key=lambda f: f.stat().st_mtime)
        st = newest.stat()
        return st.st_mtime > since and st.st_size > 0 and time.time() - st.st_mtime < 15

    def _screen_cmd(self, run: dict) -> list[str]:
        t = cfg.get("captura.tela", {}) or {}
        fps = int(t.get("fps", 30))
        fonte = (t.get("fonte") or "desktop").strip()
        audio = (t.get("dispositivo_audio") or "").strip()
        res = str(t.get("resolucao") or "1920x1080")
        crf = int(t.get("qualidade_crf", 23))
        if sys.platform != "win32":
            raise RuntimeError("A captura de tela foi feita para Windows (gdigrab/dshow)")
        if not audio:
            raise RuntimeError("Configure captura.tela.dispositivo_audio (veja: python -m app dispositivos)")
        video_in = ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "0",
                    "-i", "desktop" if fonte == "desktop" else f"title={fonte}"]
        audio_in = ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={audio}"]
        enc = ffmpeg_utils.best_h264_encoder(cfg.get("edicao.encoder", "auto"))
        w, h = res.lower().split("x")
        venc = ffmpeg_utils.encoder_args(enc, 12000, fast=True)
        if enc == "libx264":
            venc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-tune", "zerolatency"]
        return [ffmpeg_utils.ffmpeg_bin(), "-hide_banner", "-loglevel", "warning",
                "-thread_queue_size", "1024", *video_in, "-thread_queue_size", "1024", *audio_in,
                "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                       f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                *venc, "-g", str(fps * 2), "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                "-async", "1", *self._ffmpeg_out(run)]

    # ------------------------------------------------------------ execução
    def _new_run(self) -> dict:
        first = segments.next_index(self.session_id, self.dir)
        offset = segments.session_end_s(self.session_id)
        run_id = db.insert("runs", session_id=self.session_id, wall_start=time.time(),
                           offset_s=offset, first_index=first)
        return db.q1("SELECT * FROM runs WHERE id=?", run_id)  # type: ignore[return-value]

    def _launch(self, run: dict) -> None:
        kw = ffmpeg_utils.popen_kwargs()
        self._procs = []
        # stderr vai para arquivos (um pipe cheio travaria o processo em lives longas)
        self._logfiles = [self.dir / f"run_{run['id']}_{n}.log" for n in ("fonte", "ffmpeg")]
        src_log = self._logfiles[0].open("wb")
        ff_log = self._logfiles[1].open("wb")
        try:
            if self.mode == "streamlink":
                sl = subprocess.Popen(self._streamlink_cmd(), stdout=subprocess.PIPE,
                                      stderr=src_log, **kw)
                ff = subprocess.Popen([ffmpeg_utils.ffmpeg_bin(), "-hide_banner", "-loglevel", "warning",
                                       "-fflags", "+genpts+discardcorrupt", "-i", "pipe:0",
                                       "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                                       *self._ffmpeg_out(run)],
                                      stdin=sl.stdout, stderr=ff_log, **kw)
                if sl.stdout:
                    sl.stdout.close()  # o FFmpeg é dono do pipe agora
                self._procs = [sl, ff]
            else:
                ff = subprocess.Popen(self._screen_cmd(run), stdin=subprocess.PIPE,
                                      stderr=ff_log, **kw)
                self._procs = [ff]
        finally:
            src_log.close()
            ff_log.close()

    def _terminate(self) -> None:
        procs = list(self._procs)
        if not procs:
            return
        try:
            if self.mode == "streamlink":
                procs[0].terminate()            # streamlink sai → FFmpeg recebe EOF e fecha o arquivo
            elif procs[0].stdin:
                procs[0].stdin.write(b"q")      # FFmpeg encerra gravando o final
                procs[0].stdin.flush()
        except Exception:
            pass
        deadline = time.time() + 15
        for p in procs:
            try:
                p.wait(timeout=max(0.5, deadline - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()

    def _stderr_tail(self) -> str:
        out = []
        for f in getattr(self, "_logfiles", []):
            try:
                out.append(f.read_bytes().decode("utf-8", "replace")[-800:])
            except OSError:
                pass
        return "\n".join(x.strip() for x in out if x.strip())

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            db.update("sessions", self.session_id, status=state)
            bus.publish("gravacao_estado", session_id=self.session_id, estado=state, canal=self.channel)

    def _loop(self) -> None:
        retry = int(cfg.get("captura.tentar_novamente_offline", 60))
        grace = float(cfg.get("captura.aguardar_fim_minutos", 10)) * 60
        ever_recorded = db.q1("SELECT COUNT(*) AS n FROM segments WHERE session_id=?",
                              self.session_id)["n"] > 0  # type: ignore[index]
        if ever_recorded:
            self.last_data = time.time()
        try:
            while not self._stop.is_set():
                run = self._new_run()
                self.current_run = run
                try:
                    self._launch(run)
                except Exception as e:
                    self.last_error = str(e)
                    log.error("Falha ao iniciar a gravação: %s", e)
                    self._set_state("erro")
                    bus.publish("gravacao_erro", session_id=self.session_id, erro=str(e))
                    break
                started = time.time()
                got_data = False
                main = self._procs[-1]
                while main.poll() is None and not self._stop.is_set():
                    if segments.poll_csv(self.session_id, run, self.dir):
                        got_data = True
                    # arquivo atual crescendo = live no ar
                    if self._latest_file_growing(started):
                        got_data = True
                        self.last_data = time.time()
                        if self.state != "gravando":
                            self.recording_since = self.recording_since or time.time()
                            self._set_state("gravando")
                    time.sleep(2)
                if self._stop.is_set():
                    self._terminate()
                segments.poll_csv(self.session_id, run, self.dir)
                segments.recover_orphans(self.session_id, run, self.dir)
                self.current_run = None
                if self._stop.is_set():
                    break
                tail = self._stderr_tail()
                if got_data or time.time() - started > 60:
                    ever_recorded = True
                    log.warning("Gravação de %s interrompida; tentando reconectar. %s",
                                self.channel, tail[-300:])
                else:
                    if "No playable streams" in tail or "error: No" in tail or not tail:
                        log.info("%s está offline; nova tentativa em %ss", self.channel, retry)
                    else:
                        log.warning("Streamlink: %s", tail[-500:])
                        self.last_error = tail[-500:]
                self._set_state("aguardando")
                if ever_recorded and self.last_data and time.time() - self.last_data > grace:
                    log.info("Live de %s não voltou em %.0f min: encerrando sessão", self.channel, grace / 60)
                    break
                self._stop.wait(retry if not got_data else 5)
        except Exception as e:
            self.last_error = str(e)
            log.exception("Erro inesperado no gravador")
        finally:
            self._terminate()
            self._procs = []
            db.update("sessions", self.session_id, status="finalizada", ended_at=time.time())
            self.state = "finalizada"
            bus.publish("gravacao_finalizada", session_id=self.session_id, canal=self.channel)
            log.info("Sessão %s (%s) finalizada", self.session_id, self.channel)
