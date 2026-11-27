"""Renderização final do corte (9:16, legendas, zoom, sem silêncios) + validação.

O vídeo é gerado como ``.tmp.mp4``, conferido pelo ffprobe e só então
renomeado e marcado como "pronto". Nada é enviado antes disso.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from ..core import db, ffmpeg_utils, paths
from ..core.config import cfg
from ..core.events import bus
from ..translation import subtitles, translator
from . import layouts

log = logging.getLogger("edicao")

_SIL_START = re.compile(r"silence_start: (-?[\d.]+)")
_SIL_END = re.compile(r"silence_end: (-?[\d.]+)")


class RenderError(RuntimeError):
    pass


def _inputs(clip: dict) -> tuple[list[str], list[dict], float]:
    segs = db.q("SELECT * FROM segments WHERE session_id=? AND start_s < ? AND start_s + duration_s > ? "
                "ORDER BY start_s", clip["session_id"], clip["end_s"], clip["start_s"])
    if not segs:
        raise RenderError("Segmentos de origem não encontrados (foram apagados?)")
    args, parts = [], []
    for s in segs:
        a = max(0.0, clip["start_s"] - s["start_s"])
        b = min(s["duration_s"], clip["end_s"] - s["start_s"])
        if b - a < 0.05:
            continue
        if not Path(s["path"]).exists():
            raise RenderError(f"Arquivo de origem ausente: {s['path']}")
        # Começa a ler alguns segundos ANTES do ponto do corte e corta no filtro. Pular direto
        # para o ponto (busca no .ts) às vezes cai depois do quadro-chave: o vídeo só começa no
        # quadro-chave seguinte e o início fica congelado (até ~2 s) com o áudio rodando.
        pre = min(a, PREROLL_S)
        args += ["-ss", f"{a - pre:.3f}", "-t", f"{b - a + pre:.3f}", "-i", s["path"]]
        parts.append({**s, "a": a, "b": b, "pre": pre})
    total = sum(p["b"] - p["a"] for p in parts)
    return args, parts, total


PREROLL_S = 4.0   # maior que o intervalo de quadros-chave da Twitch (2 s)


def _trims(parts: list[dict], video: bool, audio: bool) -> str:
    """Remove a leitura antecipada de cada entrada, com o MESMO deslocamento no áudio e no vídeo."""
    g = ""
    for i, p in enumerate(parts):
        pre = p.get("pre", 0.0)
        if video:
            g += f"[{i}:v]trim=start={pre:.3f},setpts=PTS-{pre:.3f}/TB[v{i}];"
        if audio:
            g += f"[{i}:a]atrim=start={pre:.3f},asetpts=PTS-{pre:.3f}/TB[a{i}];"
    return g


def _concat(parts: list[dict], has_audio: bool) -> str:
    n = len(parts)
    g = _trims(parts, True, has_audio)
    if n == 1:
        return g + "[v0]null[cv];" + ("[a0]anull[ca];" if has_audio else "")
    if has_audio:
        ins = "".join(f"[v{i}][a{i}]" for i in range(n))
        return g + f"{ins}concat=n={n}:v=1:a=1[cv][ca];"
    ins = "".join(f"[v{i}]" for i in range(n))
    return g + f"{ins}concat=n={n}:v=1:a=0[cv];"


def detect_silences(in_args: list[str], parts: list[dict], min_len: float) -> list[tuple[float, float]]:
    n = len(parts)
    graph = _trims(parts, False, True)
    graph += (("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[ca];") if n > 1
              else "[a0]anull[ca];")
    graph += f"[ca]silencedetect=noise=-38dB:d={min_len:.2f}[out]"
    r = ffmpeg_utils.run([*in_args, "-filter_complex", graph, "-map", "[out]", "-f", "null", "-"],
                         check=False, timeout=600)
    err = (r.stderr or b"").decode("utf-8", "replace")
    starts = [float(x) for x in _SIL_START.findall(err)]
    ends = [float(x) for x in _SIL_END.findall(err)]
    return [(max(0.0, a), b) for a, b in zip(starts, ends) if b > a]


def keep_intervals(total: float, silences: list[tuple[float, float]], min_len: float,
                   pad: float = 0.25) -> list[tuple[float, float]]:
    cut = [(a + pad, b - pad) for a, b in silences if b - a >= min_len and b - a - 2 * pad > 0.3]
    keep, cur = [], 0.0
    for a, b in cut:
        if a > cur:
            keep.append((round(cur, 3), round(a, 3)))
        cur = max(cur, b)
    if cur < total:
        keep.append((round(cur, 3), round(total, 3)))
    return [(a, b) for a, b in keep if b - a > 0.05] or [(0.0, total)]


def _sentences(clip: dict) -> list[dict]:
    rows = db.q("SELECT transcript FROM segments WHERE session_id=? AND transcript IS NOT NULL "
                "AND start_s < ? AND start_s + duration_s > ? ORDER BY start_s",
                clip["session_id"], clip["end_s"] + 1, clip["start_s"] - 1)
    out = []
    a0, b0 = clip["start_s"], clip["end_s"]
    for r in rows:
        for s in json.loads(r["transcript"]).get("segments", []):
            if s["end"] <= a0 or s["start"] >= b0:
                continue
            words = [{**w, "start": max(0.0, w["start"] - a0), "end": min(b0 - a0, w["end"] - a0)}
                     for w in s.get("words", []) if a0 <= (w["start"] + w["end"]) / 2 <= b0]
            text = " ".join(w["word"].strip() for w in words) if words else s["text"]
            if not text.strip():
                continue
            out.append({"start": max(0.0, s["start"] - a0), "end": min(b0 - a0, s["end"] - a0),
                        "text": text.strip(), "words": words})
    return out


def output_size(src_w: int, src_h: int) -> tuple[int, int]:
    return (1080, 1920) if src_h >= 900 else (720, 1280)


def validate(path: Path, expected: float, w: int, h: int, need_audio: bool, limit_mb: float) -> dict:
    info = ffmpeg_utils.media_info(path)
    problems = []
    if not info["has_video"]:
        problems.append("sem vídeo")
    if need_audio and not info["has_audio"]:
        problems.append("sem áudio")
    if (info["width"], info["height"]) != (w, h):
        problems.append(f"resolução {info['width']}x{info['height']} (esperado {w}x{h})")
    if abs(info["duration"] - expected) > 1.5:
        problems.append(f"duração {info['duration']:.1f}s (esperado {expected:.1f}s)")
    if info["size"] > limit_mb * 1024 * 1024 * 1.04:
        problems.append(f"arquivo com {info['size'] / 1048576:.1f} MB (limite {limit_mb} MB)")
    if problems:
        raise RenderError("Validação falhou: " + "; ".join(problems))
    return info


def render(clip_id: int) -> Path:
    clip = db.q1("SELECT * FROM clips WHERE id=?", clip_id)
    if not clip:
        raise RenderError("Corte inexistente")
    sess = db.q1("SELECT * FROM sessions WHERE id=?", clip["session_id"])
    assert sess
    in_args, parts, total = _inputs(clip)
    n = len(parts)
    src = ffmpeg_utils.media_info(parts[0]["path"])
    sw, sh = src["width"] or 1920, src["height"] or 1080
    has_audio = src["has_audio"]
    # 30 qps por padrão: Shorts/Reels/TikTok recomprimem de qualquer jeito, e 60 qps pesado faz
    # o player do Telegram travar no celular (imagem para, som continua → voz fora de sincronia)
    fps = min(float(cfg.get("edicao.fps_max", 30)), round(src["fps"]) or 30.0)
    W, H = output_size(sw, sh)

    out_dir = paths.CLIPS / f"{sess['id']:04d}_{sess['channel']}"
    work = out_dir / f"_work_{clip_id}"
    work.mkdir(parents=True, exist_ok=True)

    # 1) silêncios
    keep = [(0.0, total)]
    min_sil = float(cfg.get("cortes.silencio_minimo_s", 1.5))
    if cfg.get("cortes.remover_silencios", True) and has_audio:
        sil = detect_silences(in_args, parts, min_sil)
        keep = keep_intervals(total, sil, min_sil)
    tmap = subtitles.TimeMap(keep)
    final_len = tmap.total
    peak_out = tmap(clip["peak_s"] - clip["start_s"])

    # 2) layout + zoom
    st = cfg.streamer(sess["channel"])
    zoom = float(cfg.get("cortes.zoom_intensidade", 1.12)) if cfg.get("cortes.zoom", True) else 1.0
    cat_row = (db.q1("SELECT category FROM categories WHERE session_id=? AND t<=? ORDER BY t DESC, id DESC "
                     "LIMIT 1", sess["id"], clip["peak_s"])
               or db.q1("SELECT category FROM categories WHERE session_id=? ORDER BY t, id LIMIT 1", sess["id"]))
    category = cat_row["category"] if cat_row else None
    layout_name = layouts.resolve(st, category)
    lay = layouts.build(layout_name, sw, sh, W, H, st, fps, zoom, peak_out)

    # 3) legendas
    sub_filter = ""
    srt_text = ""
    translated_flag = False
    if cfg.get("legendas.ativo", True):
        sents = _sentences(clip)
        dst = cfg.get("legendas.traduzir_para", "pt") or "pt"
        lang = sess.get("language")
        translated = None
        if sents and translator.needs_translation(lang, dst):
            tr, ok = translator.translate_lines([s["text"] for s in sents], lang, dst,
                                                context=clip.get("description") or "")
            if ok:
                translated, translated_flag = tr, True
        cues = subtitles.build_cues(sents, translated, int(cfg.get("legendas.palavras_por_bloco", 4)),
                                    tmap, final_len)
        if cues:
            pos = cfg.get("legendas.posicao_vertical", "auto")
            pos_frac = lay.sub_pos if pos in (None, "auto") else float(pos)
            subtitles.write_ass(cues, work / "legendas.ass", W, H,
                                font=cfg.get("legendas.fonte", "Arial Black"),
                                size=int(cfg.get("legendas.tamanho", 64)),
                                uppercase=bool(cfg.get("legendas.maiusculas", True)),
                                pos_frac=min(0.92, max(0.08, pos_frac)))
            sub_filter = ",ass=legendas.ass"
            srt_text = subtitles.to_srt(cues)

    # 4) grafo de filtros
    g = _concat(parts, has_audio)
    sel = ""
    if len(keep) > 1 or keep[0] != (0.0, total):
        # Mantém os trechos e "puxa" cada um para trás pelo tamanho dos silêncios removidos
        # antes dele. O mesmo deslocamento vale para áudio e vídeo, então a sincronia da
        # fonte é preservada (renumerar os quadros, como antes, atrasava a voz ~0,2 s).
        expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in keep)
        shift = "+".join(f"gte(T,{keep[i][0] - 0.0005:.4f})*{keep[i][0] - keep[i - 1][1]:.4f}"
                         for i in range(1, len(keep))) or "0"
        sel = f",select='{expr}',setpts='PTS-({shift})/TB'"
        asel = (f"asetnsamples=n=240:p=0,aselect='{expr}',asetpts='PTS-({shift})/TB',"
                f"aresample=async=1:min_hard_comp=0.001:first_pts=0,")   # blocos de 5 ms: corte do áudio mais preciso
    else:
        asel = ""
    g += f"[cv]fps={fps:g}{sel},format=yuv420p[vin];"
    g += lay.filter + ";"
    g += f"[vlay]format=yuv420p{sub_filter}[vout]"
    fade_out = max(0.0, final_len - 0.3)
    if has_audio:
        # ajuste de sincronia do streamer (webcam atrasada em relação ao microfone é comum):
        # positivo = atrasa a voz; negativo = adianta a voz
        sync_ms = int(st.get("atraso_audio_ms") or 0)
        if sync_ms > 0:
            shift_a = f"adelay={sync_ms}:all=1,atrim=0:{total:.3f},"
        elif sync_ms < 0:
            shift_a = (f"atrim=start={-sync_ms / 1000:.3f},asetpts=PTS-STARTPTS,"
                       f"apad=whole_dur={total:.3f},")
        else:
            shift_a = ""
        g += (f";[ca]{shift_a}{asel}afade=t=in:st=0:d=0.25,afade=t=out:st={fade_out:.2f}:d=0.3,"
              f"aresample=48000[aout]")
    audio_map = ["-map", "[aout]"] if has_audio else []

    limit_mb = float(cfg.get("edicao.limite_telegram_mb", 48))
    max_kbps = int(float(cfg.get("edicao.bitrate_max_mbps", 8)) * 1000)
    fit_kbps = int(limit_mb * 8 * 1024 * 0.92 / max(1.0, final_len)) - 192
    kbps = max(1500, min(max_kbps, fit_kbps))
    enc = ffmpeg_utils.best_h264_encoder(cfg.get("edicao.encoder", "auto"))

    stamp = datetime.fromtimestamp(sess["started_at"]).strftime("%Y%m%d")
    name = f"{sess['channel']}_{stamp}_{clip_id:05d}_{clip['target_s']}s"
    tmp = work / f"{name}.tmp.mp4"
    final = out_dir / f"{name}.mp4"
    def make_cmd(encoder: str) -> list[str]:
        # caminhos absolutos: o FFmpeg roda dentro da pasta de trabalho para a legenda ter
        # caminho relativo (o filtro "ass" se confunde com "C:\" no Windows)
        abs_in = [str(Path(a).resolve()) if a.lower().endswith(".ts") else a for a in in_args]
        return [ffmpeg_utils.ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error",
                *abs_in, "-filter_complex", g, "-map", "[vout]", *audio_map,
                *ffmpeg_utils.encoder_args(encoder, kbps), "-r", f"{fps:g}", "-g", str(int(fps * 2)),
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
                "-metadata", f"title={clip.get('title') or ''}", "-y", tmp.name]

    log.info("Renderizando corte %s (%s, %.0fs → %.0fs, %s, %dkbps)", clip_id,
             f"{layout_name}{' / ' + category if category else ''}", total, final_len, enc, kbps)
    r = subprocess.run(make_cmd(enc), cwd=work, capture_output=True, timeout=3600,
                       **ffmpeg_utils.popen_kwargs())
    if r.returncode != 0 and enc != "libx264":
        log.warning("Encoder %s falhou (%s); tentando libx264", enc,
                    (r.stderr or b"").decode("utf-8", "replace")[-300:])
        r = subprocess.run(make_cmd("libx264"), cwd=work, capture_output=True, timeout=3600,
                           **ffmpeg_utils.popen_kwargs())
    if r.returncode != 0:
        raise RenderError("FFmpeg falhou: " + (r.stderr or b"").decode("utf-8", "replace")[-1500:])

    info = validate(work / tmp.name, final_len, W, H, has_audio, limit_mb)
    final.unlink(missing_ok=True)
    (work / tmp.name).replace(final)
    if srt_text:
        final.with_suffix(".srt").write_text(srt_text, encoding="utf-8")
    _thumb(final, peak_out)
    shutil.rmtree(work, ignore_errors=True)
    db.update("clips", clip_id, status="pronto", path=str(final), duration_real=round(info["duration"], 2),
              size_bytes=info["size"], error=None)
    log.info("Corte %s pronto: %s (%.1fs, %.1f MB%s)", clip_id, final.name, info["duration"],
             info["size"] / 1048576, ", legendas traduzidas" if translated_flag else "")
    bus.publish("corte_pronto", clip_id=clip_id, session_id=clip["session_id"])
    return final


def _thumb(video: Path, at: float) -> None:
    try:
        ffmpeg_utils.run(["-ss", f"{max(0.0, at):.2f}", "-i", str(video), "-frames:v", "1",
                          "-vf", "scale=270:-2", "-q:v", "4", "-y", str(video.with_suffix(".jpg"))],
                         timeout=60)
    except Exception as e:
        log.debug("Miniatura não gerada: %s", e)
