"""Sinais de engajamento na linha do tempo da sessão (grade de 0,5 s).

Cada sinal vira um valor de 0 a 1 que mede "quanto este instante foge do
normal desta live" — assim um streamer que fala sempre alto não vira
"momento bom" o tempo todo, só os picos acima do padrão dele.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

import numpy as np

from ..core import db

HOP = 0.5

# Reações típicas do chat da Twitch (peso de cada uma)
CHAT_REACTIONS: dict[str, float] = {
    "kekw": 1.0, "lul": 0.9, "lulw": 1.0, "omegalul": 1.2, "lmao": 1.0, "lmfao": 1.0,
    "icant": 1.0, "kekl": 1.0, "xd": 0.6, "haha": 0.6, "jaja": 0.6, "kkk": 0.7,
    "pog": 1.0, "poggers": 1.0, "pogchamp": 1.0, "pogu": 1.0, "wow": 0.6, "omg": 0.8,
    "monkas": 0.8, "pepega": 0.6, "wtf": 0.8, "holy": 0.6, "clip": 1.6, "clipped": 1.6,
    "clip it": 2.0, "!clip": 2.0, "w": 0.5, "ww": 0.6, "www": 0.7, "l": 0.3, "aware": 0.5,
    "o7": 0.5, "gg": 0.4, "ez": 0.4, "letsgo": 0.8, "pausechamp": 0.7, "sadge": 0.5,
}
_WORD = re.compile(r"[\w!']+", re.UNICODE)


def chat_reaction_score(text: str) -> float:
    t = text.lower()
    tokens = _WORD.findall(t)
    s = 0.0
    for tok in tokens:
        if tok in CHAT_REACTIONS:
            s += CHAT_REACTIONS[tok]
        elif tok.startswith("kkk") or tok.startswith("hahaha") or tok.startswith("jajaja"):
            s += 0.8
    if "clip it" in t or "clip that" in t:
        s += 2.0
    if text.isupper() and len(text) > 6:
        s += 0.3
    return min(s, 3.0)


@dataclass
class Timeline:
    t0: float
    n: int
    loud: np.ndarray
    centroid: np.ndarray
    flux: np.ndarray
    motion: np.ndarray
    scene: np.ndarray
    chat_count: np.ndarray
    chat_react: np.ndarray
    words: np.ndarray
    covered: np.ndarray                     # True onde há gravação
    transcript: list[dict] = field(default_factory=list)

    def idx(self, t: float) -> int:
        return int(np.clip(round((t - self.t0) / HOP), 0, self.n - 1))

    def time(self, i: int) -> float:
        return self.t0 + i * HOP


def build(session_id: int) -> Timeline:
    segs = db.q("SELECT * FROM segments WHERE session_id=? AND features IS NOT NULL ORDER BY start_s",
                session_id)
    end = max((s["start_s"] + s["duration_s"] for s in segs), default=0.0)
    n = max(1, int(np.ceil(end / HOP)) + 1)
    z = lambda fill=0.0: np.full(n, fill, dtype=np.float32)  # noqa: E731
    tl = Timeline(0.0, n, z(-90.0), z(), z(), z(), z(), z(), z(), z(), np.zeros(n, dtype=bool))
    for s in segs:
        f = json.loads(s["features"])
        i0 = int(round(s["start_s"] / HOP))
        for key, arr in (("loudness_db", tl.loud), ("centroid_hz", tl.centroid), ("flux", tl.flux),
                         ("motion", tl.motion), ("scene", tl.scene)):
            vals = np.asarray(f.get(key, []), dtype=np.float32)
            k = min(len(vals), n - i0)
            if k > 0:
                arr[i0:i0 + k] = vals[:k]
        k = min(int(round(s["duration_s"] / HOP)), n - i0)
        tl.covered[i0:i0 + max(0, k)] = True
        if s["transcript"]:
            tr = json.loads(s["transcript"])
            for seg in tr.get("segments", []):
                tl.transcript.append(seg)
                for w in seg.get("words", []):
                    tl.words[tl.idx(w["start"])] += 1
    for r in db.q("SELECT t, text FROM chat WHERE session_id=? AND t<=?", session_id, end):
        i = tl.idx(r["t"])
        tl.chat_count[i] += 1
        tl.chat_react[i] += chat_reaction_score(r["text"] or "")
    tl.transcript.sort(key=lambda s: s["start"])
    return tl


# ------------------------------------------------------------------ normalização
def _smooth(x: np.ndarray, seconds: float) -> np.ndarray:
    k = max(1, int(round(seconds / HOP)))
    if k <= 1:
        return x.astype(np.float32)
    kernel = np.ones(k, dtype=np.float32) / k
    return np.convolve(x, kernel, mode="same").astype(np.float32)


def _rolling_baseline(x: np.ndarray, mask: np.ndarray, window_s: float = 600) -> tuple[np.ndarray, np.ndarray]:
    """Mediana e desvio robusto (MAD) em blocos de ~10 min."""
    n = len(x)
    block = max(20, int(window_s / HOP))
    med = np.zeros(n, dtype=np.float32)
    mad = np.ones(n, dtype=np.float32)
    valid_all = x[mask] if mask.any() else x
    g_med = float(np.median(valid_all)) if valid_all.size else 0.0
    g_mad = float(np.median(np.abs(valid_all - g_med))) * 1.4826 if valid_all.size else 1.0
    for start in range(0, n, block // 2):
        lo, hi = max(0, start - block // 2), min(n, start + block)
        seg, m = x[lo:hi], mask[lo:hi]
        vals = seg[m]
        if vals.size >= 40:
            md = float(np.median(vals))
            sd = float(np.median(np.abs(vals - md))) * 1.4826
        else:
            md, sd = g_med, g_mad
        med[start:start + block // 2] = md
        mad[start:start + block // 2] = max(sd, 1e-3)
    return med, mad


def _z01(x: np.ndarray, mask: np.ndarray, floor_sd: float, lo: float = 0.8, hi: float = 4.0) -> np.ndarray:
    med, mad = _rolling_baseline(x, mask)
    z = (x - med) / np.maximum(mad, floor_sd)
    out = np.clip((z - lo) / (hi - lo), 0.0, 1.0)
    out[~mask] = 0.0
    return out.astype(np.float32)


def scores(tl: Timeline) -> dict[str, np.ndarray]:
    """Sinais normalizados (0–1) por instante: audio, chat, fala, visual."""
    m = tl.covered
    loud = _smooth(tl.loud, 1.5)
    a_loud = _z01(loud, m, floor_sd=3.0)
    a_flux = _z01(_smooth(tl.flux, 1.0), m, floor_sd=0.02)
    # grito/comemoração: alto + agudo ao mesmo tempo
    a_bright = _z01(_smooth(tl.centroid, 1.0), m, floor_sd=150.0)
    audio = np.clip(0.6 * a_loud + 0.2 * a_flux + 0.35 * np.minimum(a_loud, a_bright), 0, 1)

    chat_rate = _smooth(tl.chat_count, 6.0)
    chat_react = _smooth(tl.chat_react, 6.0)
    has_chat = tl.chat_count.sum() > 20
    if has_chat:
        c1 = _z01(chat_rate, m, floor_sd=0.15, lo=1.0, hi=5.0)
        c2 = np.clip(chat_react / (np.percentile(chat_react[m], 99) + 1e-6 if m.any() else 1.0), 0, 1)
        chat = np.clip(0.6 * c1 + 0.5 * c2, 0, 1)
    else:
        chat = np.zeros(tl.n, dtype=np.float32)

    speech = _z01(_smooth(tl.words, 4.0), m, floor_sd=0.3, lo=0.5, hi=3.5)
    visual = np.clip(0.7 * _z01(_smooth(tl.motion, 1.5), m, floor_sd=0.01)
                     + 0.5 * _z01(tl.scene, m, floor_sd=0.02, lo=2.0, hi=6.0), 0, 1)
    return {"audio": audio.astype(np.float32), "chat": chat.astype(np.float32),
            "fala": speech.astype(np.float32), "visual": visual.astype(np.float32),
            "has_chat": np.array([has_chat])}


def weights(has_chat: bool, cfg_weights: dict) -> dict[str, float]:
    w = {k: float(cfg_weights.get(k, 0)) for k in ("audio", "chat", "fala", "visual")}
    if not has_chat:
        w["chat"] = 0.0
    total = sum(w.values()) or 1.0
    return {k: v / total for k, v in w.items()}


def find_peaks(combined: np.ndarray, t_from: float, t_to: float, min_dist_s: float,
               max_peaks: int, min_value: float) -> list[int]:
    """Máximos locais dentro de [t_from, t_to), separados por ``min_dist_s``."""
    lo, hi = max(0, int(t_from / HOP)), min(len(combined), int(t_to / HOP))
    if hi <= lo:
        return []
    order = np.argsort(combined[lo:hi])[::-1] + lo
    dist = int(min_dist_s / HOP)
    chosen: list[int] = []
    for i in order:
        if combined[i] < min_value or len(chosen) >= max_peaks:
            break
        if all(abs(i - j) >= dist for j in chosen):
            chosen.append(int(i))
    return sorted(chosen)
