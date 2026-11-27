"""Extração de sinais de áudio e vídeo de um segmento.

Uma única chamada do FFmpeg gera:
  * um WAV 16 kHz mono (usado pelo Whisper e pela análise de áudio);
  * quadros minúsculos em tons de cinza (2 por segundo, 160x90) lidos direto
    na memória para medir movimento e cortes de cena.

Isso é bem mais leve que abrir o vídeo 1080p60 inteiro no OpenCV.
"""
from __future__ import annotations

import logging
import subprocess
import wave
from pathlib import Path

import numpy as np

from ..core import ffmpeg_utils

log = logging.getLogger("processamento.midia")

SR = 16000
HOP = 0.5           # resolução dos sinais (segundos)
FW, FH, FPS = 160, 90, 2


def extract(segment: Path, wav_out: Path) -> np.ndarray:
    """Gera o WAV e devolve os quadros (N, FH, FW) uint8."""
    has_audio = ffmpeg_utils.media_info(segment)["has_audio"]
    cmd = [ffmpeg_utils.ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
           "-i", str(segment)]
    if has_audio:
        cmd += ["-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(wav_out)]
    else:
        wav_out.unlink(missing_ok=True)
    cmd += ["-map", "0:v:0", "-vf", f"fps={FPS},scale={FW}:{FH}:flags=fast_bilinear,format=gray",
            "-f", "rawvideo", "pipe:1"]
    r = subprocess.run(cmd, capture_output=True, timeout=1800, **ffmpeg_utils.popen_kwargs())
    if r.returncode != 0:
        raise RuntimeError("FFmpeg não conseguiu ler o segmento: " +
                           r.stderr.decode("utf-8", "replace")[-800:])
    raw = np.frombuffer(r.stdout, dtype=np.uint8)
    n = raw.size // (FW * FH)
    return raw[: n * FW * FH].reshape(n, FH, FW)


def read_wav(path: Path) -> np.ndarray:
    if not path.exists() or path.stat().st_size < 100:
        return np.zeros(0, dtype=np.float32)
    with wave.open(str(path), "rb") as w:
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def audio_features(samples: np.ndarray, duration: float) -> dict[str, list[float]]:
    """Por janela de 0,5 s: volume (dB), brilho espectral e 'aspereza' (grito)."""
    hop = int(SR * HOP)
    n = max(1, int(round(duration / HOP)))
    loud, bright, flux = [], [], []
    prev_spec = None
    window = np.hanning(hop) if hop > 1 else np.ones(1)
    freqs = np.fft.rfftfreq(hop, 1 / SR)
    for i in range(n):
        chunk = samples[i * hop:(i + 1) * hop]
        if chunk.size < hop:
            chunk = np.pad(chunk, (0, hop - chunk.size))
        rms = float(np.sqrt(np.mean(chunk ** 2)) + 1e-9)
        loud.append(round(20 * np.log10(rms), 2))
        spec = np.abs(np.fft.rfft(chunk * window))
        tot = float(spec.sum()) + 1e-9
        bright.append(round(float((spec * freqs).sum() / tot), 1))   # centróide (Hz)
        if prev_spec is not None:
            d = spec / tot - prev_spec
            flux.append(round(float(np.sum(np.clip(d, 0, None))), 4))
        else:
            flux.append(0.0)
        prev_spec = spec / tot
    return {"loudness_db": loud, "centroid_hz": bright, "flux": flux}


def visual_features(frames: np.ndarray, duration: float) -> dict[str, list[float]]:
    """Movimento médio e cortes de cena, alinhados à grade de 0,5 s."""
    n = max(1, int(round(duration / HOP)))
    motion = [0.0] * n
    cut = [0.0] * n
    if len(frames) >= 2:
        f = frames.astype(np.int16)
        diff = np.abs(f[1:] - f[:-1]).mean(axis=(1, 2)) / 255.0
        # histograma para detectar troca de cena
        hists = np.stack([np.histogram(x, bins=32, range=(0, 255))[0] for x in frames]).astype(np.float32)
        hists /= hists.sum(axis=1, keepdims=True) + 1e-9
        hdist = 0.5 * np.abs(hists[1:] - hists[:-1]).sum(axis=1)
        for k in range(len(diff)):
            t = (k + 1) / FPS
            i = min(n - 1, int(t / HOP))
            motion[i] = max(motion[i], round(float(diff[k]), 4))
            cut[i] = max(cut[i], round(float(hdist[k]), 4))
    return {"motion": motion, "scene": cut}


def analyze_segment(segment: Path, work_dir: Path, duration: float) -> tuple[Path, dict]:
    work_dir.mkdir(parents=True, exist_ok=True)
    wav = work_dir / (segment.stem + ".wav")
    frames = extract(segment, wav)
    samples = read_wav(wav)
    real_dur = samples.size / SR if samples.size else duration
    dur = max(duration, real_dur)
    feats = {"hop": HOP, **audio_features(samples, dur), **visual_features(frames, dur)}
    feats["has_audio"] = bool(samples.size)
    return wav, feats
