"""Escolha do início e do fim de cada corte.

Regras:
  * mais contexto antes do pico do que depois (a graça está na preparação);
  * nunca começar ou terminar no meio de uma frase, quando der para evitar;
  * respeitar a sugestão do LLM sobre onde a situação começa/termina;
  * ficar perto da duração pedida (30/45/60 s).
"""
from __future__ import annotations


def _sentence_at(transcript: list[dict], t: float) -> dict | None:
    for s in transcript:
        if s["start"] - 0.05 <= t <= s["end"] + 0.05:
            return s
    return None


def _snap_start(transcript: list[dict], t: float, back: float = 4.0, fwd: float = 3.0) -> float:
    s = _sentence_at(transcript, t)
    if not s:
        return t  # já está numa pausa
    if t - s["start"] <= back:
        return max(0.0, s["start"] - 0.25)          # volta até o começo da frase
    nxt = next((x for x in transcript if x["start"] > t), None)
    if nxt and nxt["start"] - t <= fwd:
        return nxt["start"] - 0.25                  # ou pula para a próxima frase
    # frase muito longa: começa no começo de uma palavra
    for w in s.get("words", []):
        if w["start"] >= t:
            return w["start"] - 0.1
    return t


def _snap_end(transcript: list[dict], t: float, fwd: float = 4.0, back: float = 3.0) -> float:
    s = _sentence_at(transcript, t)
    if not s:
        return t
    if s["end"] - t <= fwd:
        return s["end"] + 0.4                       # deixa a frase terminar
    prev = [x for x in transcript if x["end"] < t]
    if prev and t - prev[-1]["end"] <= back:
        return prev[-1]["end"] + 0.4
    last = None
    for w in s.get("words", []):
        if w["end"] <= t:
            last = w["end"]
    return (last + 0.15) if last else t


def choose(peak: float, target: float, transcript: list[dict], media_end: float,
           hint_start: float | None = None, hint_end: float | None = None,
           pre_ratio: float = 0.6) -> tuple[float, float]:
    """Devolve (início, fim) em segundos da sessão."""
    lo, hi = max(target - 6, target * 0.8), target + 4
    start = peak - target * pre_ratio
    end = start + target
    if hint_start is not None and hint_end is not None and hint_end > hint_start:
        hs, he = peak + max(-120, hint_start), peak + min(90, hint_end)
        span = he - hs
        if span <= target:
            pad = target - span
            start, end = hs - pad * 0.6, he + pad * 0.4
        else:
            # situação maior que o corte: mantém o pico com contexto antes
            start = max(hs, peak - target * pre_ratio)
            end = start + target
    start = max(0.0, start)
    end = min(media_end, max(end, start + lo))
    start = max(0.0, min(start, end - lo))

    s2 = _snap_start(transcript, start)
    e2 = _snap_end(transcript, end)
    if lo <= e2 - s2 <= hi and s2 <= peak - 2 and e2 >= peak + 2:
        start, end = s2, e2
    elif lo <= e2 - start <= hi and e2 >= peak + 2:
        end = e2
    elif lo <= end - s2 <= hi and s2 <= peak - 2:
        start = s2
    start = max(0.0, start)
    end = min(media_end, end)
    return round(start, 2), round(end, 2)
