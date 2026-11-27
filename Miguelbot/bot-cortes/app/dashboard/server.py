"""Painel web (Starlette + WebSocket). Abra http://127.0.0.1:8765"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..ai import llm
from ..core import db, ffmpeg_utils, paths
from ..core.config import EDITABLE, cfg
from ..core.events import bus
from ..telegram_bot.bot import counts, requeue_clip

if TYPE_CHECKING:
    from ..main import App

log = logging.getLogger("painel")


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"erro": msg}, status_code=code)


def build(app_ctx: "App") -> Starlette:
    cap, pipe, tg = app_ctx.capture, app_ctx.pipeline, app_ctx.telegram
    mon = getattr(app_ctx, "monitor", None)

    def status_payload() -> dict:
        st = cap.status()
        sids = st.get("sessoes") or []
        if not sids:
            last = db.q1("SELECT id FROM sessions ORDER BY id DESC LIMIT 1")
            sids = [last["id"]] if last else []
        cont = {"momentos": 0, "prontos": 0, "enviados": 0, "analisados": 0}
        for sid in sids:
            for k, v in counts(sid).items():
                cont[k] += v
        for g in st.get("gravacoes", []):
            g["contagem"] = counts(g["sessao"])
        total = db.q1("SELECT COUNT(*) AS n FROM clips WHERE status IN ('pronto','enviado')") or {"n": 0}
        disk = shutil.disk_usage(paths.DATA)
        ls = llm.status()
        return {
            "captura": st, "sessao_id": sids[0] if sids else None, "contagem": cont, "cortes_total": total["n"],
            "pipeline": pipe.current,
            "fila": db.q1("SELECT (SELECT COUNT(*) FROM segments WHERE status IN ('gravado','processando')) AS seg,"
                          " (SELECT COUNT(*) FROM clips WHERE status IN ('candidato','renderizando')) AS cortes"),
            "ia": ls, "whisper": {"modelo": pipe.transcriber.model_name or "(carrega no 1º uso)",
                                  "dispositivo": pipe.transcriber.device},
            "telegram": {"ok": tg.ok, "bot": tg.username, "chats": len(tg.allowed)},
            "disco_livre_gb": round(disk.free / 1e9, 1),
            "monitor": mon.status() if mon else {"configurado": False, "ao_vivo": []},
        }

    async def index(_r: Request) -> Response:
        return FileResponse(paths.STATIC / "index.html")

    async def api_status(_r: Request) -> Response:
        return JSONResponse(await asyncio.to_thread(status_payload))

    async def api_gravar(r: Request) -> Response:
        body = await r.json()
        try:
            st = await asyncio.to_thread(cap.start, str(body.get("canal", "")), body.get("modo") or None)
            return JSONResponse(st)
        except (ValueError, PermissionError, RuntimeError) as e:
            return _err(str(e))

    async def api_parar(r: Request) -> Response:
        try:
            body = await r.json() if await r.body() else {}
            return JSONResponse(await asyncio.to_thread(cap.stop, (body or {}).get("canal") or None))
        except RuntimeError as e:
            return _err(str(e))

    async def api_cortes(r: Request) -> Response:
        limit = min(200, int(r.query_params.get("limit", 60)))
        todos = r.query_params.get("todos") == "1"
        where = "" if todos else "WHERE c.status IN ('pronto','enviado','renderizando','candidato','erro')"
        rows = db.q(f"SELECT c.id, c.session_id, c.group_id, c.peak_s, c.start_s, c.end_s, c.target_s, "
                    f"c.score, c.category, c.reason, c.description, c.title, c.status, c.duration_real, "
                    f"c.size_bytes, c.error, c.created_at, c.sent_at, c.feedback, c.signals, s.channel "
                    f"FROM clips c JOIN sessions s ON s.id=c.session_id {where} "
                    f"ORDER BY c.id DESC LIMIT ?", limit)
        for x in rows:
            x["signals"] = json.loads(x["signals"] or "{}")
        return JSONResponse(rows)

    def _clip_file(cid: int, suffix: str) -> Path | None:
        c = db.q1("SELECT path FROM clips WHERE id=?", cid)
        if not c or not c["path"]:
            return None
        p = Path(c["path"]).with_suffix(suffix)
        return p if p.exists() else None

    async def api_video(r: Request) -> Response:
        p = _clip_file(int(r.path_params["cid"]), ".mp4")
        return FileResponse(p, media_type="video/mp4") if p else _err("vídeo não encontrado", 404)

    async def api_thumb(r: Request) -> Response:
        p = _clip_file(int(r.path_params["cid"]), ".jpg")
        return FileResponse(p, media_type="image/jpeg") if p else Response(status_code=404)

    async def api_enviar(r: Request) -> Response:
        if not tg.ok:
            return _err("Telegram não configurado")
        ok = await asyncio.to_thread(tg.send_clip, int(r.path_params["cid"]))
        return JSONResponse({"ok": ok}) if ok else _err("Corte não está pronto")

    async def api_refazer(r: Request) -> Response:
        try:
            cid = await asyncio.to_thread(requeue_clip, int(r.path_params["cid"]))
            return JSONResponse({"ok": True, "id": cid})
        except ValueError as e:
            return _err(str(e))

    async def api_avaliar(r: Request) -> Response:
        body = await r.json()
        fb = body.get("avaliacao")
        if fb not in ("aprovado", "descartado", None):
            return _err("avaliação inválida")
        db.update("clips", int(r.path_params["cid"]), feedback=fb)
        return JSONResponse({"ok": True})

    async def api_config_get(_r: Request) -> Response:
        return JSONResponse({"ajustes": {k: cfg.get(k) for k in EDITABLE},
                             "tipos": {k: t.__name__ for k, t in EDITABLE.items()}})

    async def api_config_set(r: Request) -> Response:
        body = await r.json()
        try:
            v = cfg.set(str(body["chave"]), body.get("valor"))
            return JSONResponse({"ok": True, "valor": v})
        except (KeyError, ValueError) as e:
            return _err(str(e))

    async def api_streamer_get(r: Request) -> Response:
        return JSONResponse(cfg.streamer(r.path_params["canal"]))

    async def api_streamer_set(r: Request) -> Response:
        body = await r.json()
        allowed = {"layout", "cam", "game_focus_x", "game_fit", "atraso_audio_ms"}
        vals = {k: v for k, v in body.items() if k in allowed}
        if "atraso_audio_ms" in vals:
            try:
                vals["atraso_audio_ms"] = max(-2000, min(2000, int(vals["atraso_audio_ms"] or 0)))
            except (TypeError, ValueError):
                return _err("ajuste de sincronia inválido")
        if vals.get("layout") not in (None, "auto", "fit_blur", "center_crop", "facecam_game"):
            return _err("layout inválido")
        return JSONResponse(cfg.set_streamer(r.path_params["canal"], **vals))

    async def api_preview(r: Request) -> Response:
        canal = r.path_params["canal"].lower()
        # prefere um trecho em que ele estava JOGANDO (para marcar a webcam do layout de jogo)
        from ..editing.layouts import CHATTING
        seg = None
        for g in db.q("SELECT g.path, g.duration_s, g.session_id, g.start_s FROM segments g "
                      "JOIN sessions s ON s.id=g.session_id WHERE s.channel=? ORDER BY g.id DESC LIMIT 60", canal):
            c = db.q1("SELECT category FROM categories WHERE session_id=? AND t<=? ORDER BY t DESC LIMIT 1",
                      g["session_id"], g["start_s"] + g["duration_s"] / 2)
            if c and c["category"].strip().lower() not in CHATTING and Path(g["path"]).exists():
                seg = g
                break
        if seg is None:
            seg = db.q1("SELECT g.path, g.duration_s FROM segments g JOIN sessions s ON s.id=g.session_id "
                        "WHERE s.channel=? ORDER BY g.id DESC LIMIT 1", canal)
        if not seg or not Path(seg["path"]).exists():
            return _err("Ainda não há gravação deste canal para mostrar", 404)
        out = paths.DATA / f"preview_{canal}.jpg"
        try:
            await asyncio.to_thread(ffmpeg_utils.run, ["-ss", f"{min(5.0, seg['duration_s'] / 2):.1f}", "-i",
                                                       seg["path"], "-frames:v", "1", "-vf", "scale=960:-2",
                                                       "-q:v", "3", "-y", str(out)], 60)
        except Exception as e:
            return _err(f"Falha ao gerar prévia: {e}", 500)
        return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def api_sessoes(_r: Request) -> Response:
        rows = db.q("SELECT id, channel, mode, status, started_at, ended_at, language, stream_title FROM sessions "
                    "ORDER BY id DESC LIMIT 30")
        for s in rows:
            s.update(counts(s["id"]))
            d = db.q1("SELECT COALESCE(SUM(duration_s),0) AS d FROM segments WHERE session_id=?", s["id"])
            s["duracao_s"] = d["d"] if d else 0
        return JSONResponse(rows)

    async def api_logs(_r: Request) -> Response:
        f = paths.LOGS / "bot.log"
        if not f.exists():
            return JSONResponse({"linhas": []})
        with f.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 40000))
            lines = fh.read().decode("utf-8", "replace").splitlines()[-150:]
        return JSONResponse({"linhas": lines})

    async def ws(sock: WebSocket) -> None:
        await sock.accept()
        q = bus.open_queue()
        try:
            while True:
                events = []
                try:
                    while True:
                        events.append(q.get_nowait())
                except queue.Empty:
                    pass
                await sock.send_json({"status": await asyncio.to_thread(status_payload), "eventos": events})
                await asyncio.sleep(1.5)
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass
        finally:
            bus.close_queue(q)

    routes = [
        Route("/", index),
        Route("/api/status", api_status),
        Route("/api/gravar", api_gravar, methods=["POST"]),
        Route("/api/parar", api_parar, methods=["POST"]),
        Route("/api/cortes", api_cortes),
        Route("/api/cortes/{cid:int}/video", api_video),
        Route("/api/cortes/{cid:int}/thumb", api_thumb),
        Route("/api/cortes/{cid:int}/enviar", api_enviar, methods=["POST"]),
        Route("/api/cortes/{cid:int}/avaliar", api_avaliar, methods=["POST"]),
        Route("/api/cortes/{cid:int}/refazer", api_refazer, methods=["POST"]),
        Route("/api/config", api_config_get),
        Route("/api/config", api_config_set, methods=["POST"]),
        Route("/api/streamer/{canal}", api_streamer_get),
        Route("/api/streamer/{canal}", api_streamer_set, methods=["POST"]),
        Route("/api/preview/{canal}", api_preview),
        Route("/api/sessoes", api_sessoes),
        Route("/api/logs", api_logs),
        WebSocketRoute("/ws", ws),
    ]
    return Starlette(routes=routes)
