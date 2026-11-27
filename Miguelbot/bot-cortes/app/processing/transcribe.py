"""Reconhecimento de fala com faster-whisper (local e gratuito).

* Detecta o idioma no primeiro trecho com fala e reaproveita nos seguintes.
* Gera timestamps por palavra (usados nas legendas e nos pontos de corte).
* Usa a GPU NVIDIA se houver; se a GPU falhar, cai para a CPU sozinho.
"""
from __future__ import annotations

import glob
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

from ..core.config import cfg

log = logging.getLogger("processamento.fala")


def _add_cuda_dlls() -> None:
    """No Windows, os pacotes pip nvidia-cublas/cudnn não entram no PATH sozinhos."""
    if sys.platform != "win32":
        return
    for base in sys.path:
        for d in glob.glob(os.path.join(base, "nvidia", "*", "bin")):
            try:
                os.add_dll_directory(d)  # type: ignore[attr-defined]
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            except (OSError, AttributeError):
                pass


def cuda_available() -> bool:
    try:
        _add_cuda_dlls()
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


class Transcriber:
    def __init__(self) -> None:
        self._model: Any = None
        self._lock = threading.Lock()
        self.device = "cpu"
        self.model_name = ""

    def _pick(self) -> tuple[str, str, str]:
        dev = cfg.get("transcricao.dispositivo", "auto")
        name = cfg.get("transcricao.modelo", "auto")
        if dev == "auto":
            dev = "cuda" if cuda_available() else "cpu"
        if name == "auto":
            name = "large-v3-turbo" if dev == "cuda" else "small"
        compute = "float16" if dev == "cuda" else "int8"
        return name, dev, compute

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            from faster_whisper import WhisperModel
            name, dev, compute = self._pick()
            cpu_threads = max(2, (os.cpu_count() or 4) // 2)  # deixa metade da CPU livre
            try:
                log.info("Carregando Whisper '%s' em %s (%s)...", name, dev, compute)
                self._model = WhisperModel(name, device=dev, compute_type=compute,
                                           cpu_threads=cpu_threads)
            except Exception as e:
                if dev != "cuda":
                    raise
                log.warning("GPU indisponível para o Whisper (%s). Usando CPU.", e)
                name = "small" if cfg.get("transcricao.modelo", "auto") == "auto" else name
                dev, compute = "cpu", "int8"
                self._model = WhisperModel(name, device=dev, compute_type=compute,
                                           cpu_threads=cpu_threads)
            self.device, self.model_name = dev, name
            log.info("Whisper pronto (%s em %s)", name, dev)

    def transcribe(self, wav: Path, language: str | None = None) -> dict:
        """Retorna {"language", "segments": [{start, end, text, words:[{start,end,word}]}]}"""
        if not wav.exists():
            return {"language": language, "segments": []}
        self.load()
        lang = None if not language or language == "auto" else language
        try:
            segs, info = self._model.transcribe(
                str(wav), language=lang, task="transcribe", beam_size=5,
                vad_filter=True, vad_parameters={"min_silence_duration_ms": 500},
                word_timestamps=True, condition_on_previous_text=False)
            out = []
            for s in segs:
                words = [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word}
                         for w in (s.words or [])]
                text = s.text.strip()
                if not text:
                    continue
                out.append({"start": round(s.start, 2), "end": round(s.end, 2),
                            "text": text, "words": words,
                            "no_speech": round(float(getattr(s, "no_speech_prob", 0.0)), 3)})
        except RuntimeError as e:
            if self.device == "cuda" and ("cuda" in str(e).lower() or "cublas" in str(e).lower()
                                          or "cudnn" in str(e).lower()):
                log.warning("Erro de GPU no Whisper (%s); recarregando na CPU", e)
                return self._cpu_retry(wav, language)
            raise
        detected = getattr(info, "language", None) or lang
        return {"language": detected, "language_prob": round(float(getattr(info, "language_probability", 0) or 0), 3),
                "segments": out}

    def _cpu_retry(self, wav: Path, language: str | None) -> dict:
        from faster_whisper import WhisperModel
        with self._lock:
            name = cfg.get("transcricao.modelo", "auto")
            self._model = WhisperModel("small" if name == "auto" else name, device="cpu",
                                       compute_type="int8")
            self.device = "cpu"
        return self.transcribe(wav, language)


def offset_transcript(tr: dict, offset: float) -> dict:
    """Converte tempos do segmento para a linha do tempo da sessão."""
    segs = []
    for s in tr.get("segments", []):
        segs.append({**s, "start": round(s["start"] + offset, 2), "end": round(s["end"] + offset, 2),
                     "words": [{**w, "start": round(w["start"] + offset, 2),
                                "end": round(w["end"] + offset, 2)} for w in s.get("words", [])]})
    return {**tr, "segments": segs}
