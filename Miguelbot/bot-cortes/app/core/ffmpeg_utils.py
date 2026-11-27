"""Funções auxiliares para chamar FFmpeg/FFprobe."""
from __future__ import annotations

import functools
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from . import paths

log = logging.getLogger("ffmpeg")

# No Windows, evita abrir uma janela de console para cada processo filho.
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def popen_kwargs() -> dict:
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = CREATE_NO_WINDOW
    return kw


def _find(name: str) -> str:
    env = os.environ.get(f"{name.upper()}_PATH")
    if env and Path(env).exists():
        return env
    exe = name + (".exe" if sys.platform == "win32" else "")
    local = paths.ROOT / "tools" / "ffmpeg" / "bin" / exe
    if local.exists():
        return str(local)
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(
        f"{name} não encontrado. Instale o FFmpeg (o instalar.bat faz isso) "
        f"ou defina {name.upper()}_PATH no arquivo .env")


@functools.lru_cache(maxsize=None)
def ffmpeg_bin() -> str:
    return _find("ffmpeg")


@functools.lru_cache(maxsize=None)
def ffprobe_bin() -> str:
    return _find("ffprobe")


def run(args: Sequence[str], timeout: float | None = None, check: bool = True,
        capture: bool = True) -> subprocess.CompletedProcess:
    cmd = [ffmpeg_bin(), "-hide_banner", "-nostdin", *args]
    log.debug("ffmpeg %s", " ".join(map(str, args)))
    r = subprocess.run(cmd, capture_output=capture, timeout=timeout, **popen_kwargs())
    if check and r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace")[-2000:]
        raise RuntimeError(f"FFmpeg falhou (código {r.returncode}):\n{err}")
    return r


def probe(path: str | Path) -> dict:
    cmd = [ffprobe_bin(), "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    r = subprocess.run(cmd, capture_output=True, timeout=60, **popen_kwargs())
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe falhou para {path}: {r.stderr.decode('utf-8', 'replace')[-500:]}")
    return json.loads(r.stdout or b"{}")


def media_info(path: str | Path) -> dict:
    """Resumo útil: duração, largura, altura, fps, tem áudio."""
    p = probe(path)
    info = {"duration": float(p.get("format", {}).get("duration") or 0.0),
            "width": 0, "height": 0, "fps": 30.0, "has_audio": False, "has_video": False,
            "size": int(p.get("format", {}).get("size") or 0)}
    for s in p.get("streams", []):
        if s.get("codec_type") == "video" and not info["has_video"]:
            info["has_video"] = True
            info["width"] = int(s.get("width") or 0)
            info["height"] = int(s.get("height") or 0)
            rate = s.get("avg_frame_rate") or s.get("r_frame_rate") or "30/1"
            try:
                num, den = rate.split("/")
                fps = float(num) / float(den) if float(den) else 30.0
                info["fps"] = fps if 1 <= fps <= 240 else 30.0
            except (ValueError, ZeroDivisionError):
                pass
            if not info["duration"] and s.get("duration"):
                info["duration"] = float(s["duration"])
        elif s.get("codec_type") == "audio":
            info["has_audio"] = True
    return info


@functools.lru_cache(maxsize=None)
def available_encoders() -> set[str]:
    r = run(["-encoders"], check=False)
    out = (r.stdout or b"").decode("utf-8", "replace")
    found = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            found.add(parts[1])
    return found


@functools.lru_cache(maxsize=None)
def _encoder_works(name: str) -> bool:
    """Faz um encode de teste de 0,2 s (detecta NVENC sem GPU NVIDIA, etc.)."""
    try:
        r = run(["-f", "lavfi", "-i", "color=black:s=256x256:d=0.2", "-c:v", name,
                 "-f", "null", "-"], timeout=30, check=False)
        return r.returncode == 0
    except Exception:
        return False


@functools.lru_cache(maxsize=None)
def best_h264_encoder(preference: str = "auto") -> str:
    if preference and preference != "auto":
        return preference
    encs = available_encoders()
    for name in ("h264_nvenc", "h264_qsv", "h264_amf"):
        if name in encs and _encoder_works(name):
            log.info("Usando encoder de hardware: %s", name)
            return name
    log.info("Usando encoder por software: libx264")
    return "libx264"


def encoder_args(encoder: str, bitrate_kbps: int, fast: bool = False) -> list[str]:
    """Parâmetros de qualidade para cada encoder, com teto de bitrate."""
    br = f"{bitrate_kbps}k"
    buf = f"{bitrate_kbps * 2}k"
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4" if fast else "p5", "-rc", "vbr",
                "-cq", "21", "-b:v", br, "-maxrate", br, "-bufsize", buf, "-profile:v", "high"]
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "faster" if fast else "medium",
                "-b:v", br, "-maxrate", br, "-bufsize", buf]
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed" if fast else "balanced",
                "-rc", "vbr_peak", "-b:v", br, "-maxrate", br, "-bufsize", buf]
    return ["-c:v", "libx264", "-preset", "veryfast" if fast else "fast", "-crf", "20",
            "-maxrate", br, "-bufsize", buf, "-profile:v", "high"]
