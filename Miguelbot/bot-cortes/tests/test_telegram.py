"""Bot do Telegram contra um servidor falso da Bot API (sem internet)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.core import db
from app.core.config import cfg
from app.telegram_bot import bot as botmod
from app.telegram_bot.api import TelegramAPI

CALLS: list[tuple[str, dict]] = []
UPDATES = [
    {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/start"}},
    {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/status"}},
    {"update_id": 3, "message": {"chat": {"id": 42}, "text": "/config nota 70"}},
    {"update_id": 4, "message": {"chat": {"id": 42}, "text": "/gravar canalproibido"}},
    {"update_id": 5, "message": {"chat": {"id": 42}, "text": "/autorizar NovoCanal"}},
    {"update_id": 6, "message": {"chat": {"id": 42}, "text": "/cortes"}},
]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        ctype = self.headers.get("Content-Type", "")
        if "multipart" in ctype:
            data = {"_multipart_bytes": len(raw), "_has_video": b'name="video"' in raw,
                    "_caption": b'name="caption"' in raw}
        else:
            from urllib.parse import parse_qs
            data = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
        CALLS.append((method, data))
        result: object = True
        if method == "getMe":
            result = {"id": 1, "username": "teste_bot"}
        elif method == "getUpdates":
            off = int(data.get("offset") or 0)
            result = [u for u in UPDATES if u["update_id"] >= off]
            if not result:
                time.sleep(0.3)
        elif method in ("sendMessage", "sendVideo"):
            result = {"message_id": len(CALLS)}
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeCapture:
    def start(self, ch, mode=None):
        if not cfg.is_authorized(ch):
            raise PermissionError(f"O canal '{ch}' não está em streamers_autorizados")
        return {"canal": ch, "sessao": 1}

    def stop(self):
        return {"tempo_gravado_s": 10}

    def status(self):
        return {"ativo": False, "estado": "parado"}


class FakePipe:
    current = "ocioso"

    class transcriber:
        model_name = ""
        device = "cpu"


def test_bot_flow(env, monkeypatch, tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TESTE")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

    # um corte pronto para ser enviado automaticamente
    sid = db.insert("sessions", channel="exemplo_streamer", mode="streamlink", status="finalizada",
                    started_at=time.time(), dir=str(tmp_path))
    video = tmp_path / "c.mp4"
    video.write_bytes(b"\x00" * 2048)
    cid = db.insert("clips", session_id=sid, group_id="g", peak_s=70, start_s=50, end_s=95, target_s=45,
                    score=82, category="engracado", reason="chat explodiu", description="desc",
                    title="Título <teste>", status="pronto", path=str(video), duration_real=44.6,
                    created_at=time.time())

    b = botmod.TelegramBot(FakeCapture(), FakePipe())
    b.api = TelegramAPI("TESTE", base=base)
    b.start()
    deadline = time.time() + 8
    while time.time() < deadline and db.q1("SELECT status FROM clips WHERE id=?", cid)["status"] != "enviado":
        time.sleep(0.2)
    time.sleep(1.0)
    b.stop()
    srv.shutdown()

    methods = [m for m, _ in CALLS]
    assert "setMyCommands" in methods
    msgs = [d.get("text", "") for m, d in CALLS if m == "sendMessage"]
    assert any("Seu chat_id é" in t and "999" in t for t in msgs)          # /start de chat não autorizado
    assert any("Status" in t for t in msgs)
    assert cfg.get("ia.nota_minima") == 70                                  # /config nota 70
    assert any("canalproibido" in t and "⚠️" in t for t in msgs)            # bloqueio de canal
    assert "novocanal" in cfg.get("streamers_autorizados")
    assert any("Últimos cortes" in t for t in msgs)
    vids = [d for m, d in CALLS if m == "sendVideo"]
    assert vids and vids[0]["_has_video"] and vids[0]["_caption"]
    assert db.q1("SELECT status FROM clips WHERE id=?", cid)["status"] == "enviado"


def test_caption_escapes_html():
    cap = botmod.caption({"id": 3, "title": "a <b> & c", "category": "surpresa", "duration_real": 30,
                          "peak_s": 3725, "score": 77.4, "reason": "x", "description": "", "signals": "{}",
                          "start_s": 0, "end_s": 30}, {"channel": "canal_x"})
    assert "&lt;b&gt;" in cap and "1:02:05" in cap and "77/100" in cap
