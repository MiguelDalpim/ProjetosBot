"""Layouts verticais 9:16 (filtros FFmpeg).

  fit_blur      jogo/tela inteiro no centro + fundo desfocado (não corta nada)
  center_crop   recorte 9:16 do centro da tela (bom para "Just Chatting")
  facecam_game  facecam em cima, jogo embaixo (precisa da posição da câmera)
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Layout:
    filter: str          # filtro de [vin] até [vlay]
    sub_pos: float       # posição vertical padrão da legenda (0 topo, 1 base)


# Categorias da Twitch em que o streamer está "conversando" (sem jogo na tela)
CHATTING = {"just chatting", "conversando", "irl", "talk shows & podcasts", "asmr", "music", "música",
            "pools, hot tubs, and beaches", "art", "food & drink", "travel & outdoors", "makers & crafting",
            "fitness & health", "beauty & body art", "special events"}


def resolve(streamer: dict, category: str | None) -> str:
    """Layout final de um corte. 'auto': jogando → facecam em cima + jogo embaixo;
    conversando → recorte central no rosto."""
    layout = streamer.get("layout") or "auto"
    if layout != "auto":
        return layout
    chatting = bool(category) and category.strip().lower() in CHATTING
    if chatting:
        return "center_crop"
    cam = streamer.get("cam")
    if cam and len(cam) == 4:
        return "facecam_game"
    return "fit_blur"   # jogando, mas a câmera ainda não foi marcada no painel


def _even(x: float) -> int:
    v = int(round(x))
    return v - (v % 2)


def zoom_filter(w: int, h: int, fps: float, zoom: float, peak_out: float | None) -> str:
    """Zoom moderado e rápido ("punch-in") perto do pico, depois volta ao normal."""
    if not peak_out or zoom <= 1.001:
        return ""
    a, b = max(0.0, peak_out - 0.6), peak_out + 2.6        # janela do zoom
    ramp = 0.35
    t = f"(in/{fps:.3f})"
    env = (f"clip(({t}-{a:.2f})/{ramp},0,1)*clip(({b:.2f}-{t})/{ramp},0,1)")
    return (f",zoompan=z='1+{zoom - 1:.3f}*{env}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d=1:s={w}x{h}:fps={fps:.3f}")


def build(layout: str, sw: int, sh: int, W: int, H: int, streamer: dict, fps: float,
          zoom: float = 1.0, peak_out: float | None = None) -> Layout:
    cam = streamer.get("cam")
    if layout == "facecam_game" and not (cam and len(cam) == 4 and cam[2] > 0 and cam[3] > 0):
        layout = "fit_blur"          # sem posição da câmera não dá para montar
    fx = float(streamer.get("game_focus_x", 0.5) or 0.5)

    if layout == "center_crop":
        cw = min(sw, _even(sh * 9 / 16))
        x = int(max(0, min(sw - cw, fx * sw - cw / 2)))
        z = zoom_filter(W, H, fps, zoom, peak_out)
        f = f"[vin]crop={cw}:{sh}:{x}:0,scale={W}:{H}:flags=lanczos,setsar=1{z}[vlay]"
        return Layout(f, 0.72)

    if layout == "facecam_game":
        cam_h = _even(H * 0.34)
        game_h = H - cam_h
        cx, cy, cwf, chf = (float(v) for v in cam)
        cx_px, cy_px = int(cx * sw), int(cy * sh)
        cw_px, ch_px = max(16, _even(cwf * sw)), max(16, _even(chf * sh))
        # recorte da câmera ajustado para o formato da faixa de cima (cobre sem distorcer)
        target_ar = W / cam_h
        if cw_px / ch_px > target_ar:
            new_w = _even(ch_px * target_ar)
            cx_px += (cw_px - new_w) // 2
            cw_px = new_w
        else:
            new_h = _even(cw_px / target_ar)
            cy_px += (ch_px - new_h) // 2
            ch_px = new_h
        cx_px = max(0, min(sw - cw_px, cx_px))
        cy_px = max(0, min(sh - ch_px, cy_px))
        game_mode = streamer.get("game_fit", "preencher")
        if game_mode == "inteiro":
            gw, gh = W, _even(W * sh / sw)
            z = zoom_filter(gw, gh, fps, zoom, peak_out)
            game = (f"[g0]scale={gw}:{gh}:flags=lanczos,setsar=1{z}[gfg];"
                    f"[gb]scale={W // 4}:{game_h // 4}:force_original_aspect_ratio=increase,"
                    f"crop={W // 4}:{game_h // 4},boxblur=8:2,scale={W}:{game_h},setsar=1[gbg];"
                    f"[gbg][gfg]overlay=0:(H-h)/2[game]")
            split = "[vin]split=3[c0][g0][gb];"
        else:
            ar = W / game_h
            gcw = min(sw, _even(sh * ar))
            gx = int(max(0, min(sw - gcw, fx * sw - gcw / 2)))
            z = zoom_filter(W, game_h, fps, zoom, peak_out)
            game = f"[g0]crop={gcw}:{sh}:{gx}:0,scale={W}:{game_h}:flags=lanczos,setsar=1{z}[game]"
            split = "[vin]split=2[c0][g0];"
        f = (split +
             f"[c0]crop={cw_px}:{ch_px}:{cx_px}:{cy_px},scale={W}:{cam_h}:flags=lanczos,setsar=1[cam];"
             + game + ";"
             f"[cam][game]vstack=inputs=2[vlay]")
        return Layout(f, (cam_h / H) + 0.06)

    # fit_blur (padrão)
    fw, fh = W, _even(W * sh / sw)
    if fh > H:
        fh, fw = H, _even(H * sw / sh)
    y = max(0, int((H - fh) / 2 - H * 0.06))
    z = zoom_filter(fw, fh, fps, zoom, peak_out)
    f = (f"[vin]split=2[fg0][bg0];"
         f"[bg0]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
         f"boxblur=10:2,eq=brightness=-0.08,scale={W}:{H},setsar=1[bg];"
         f"[fg0]scale={fw}:{fh}:flags=lanczos,setsar=1{z}[fg];"
         f"[bg][fg]overlay=(W-w)/2:{y}[vlay]")
    return Layout(f, min(0.9, (y + fh) / H + 0.08))
