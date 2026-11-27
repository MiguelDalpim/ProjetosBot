"""Evita mandar cortes praticamente iguais."""
from __future__ import annotations

from difflib import SequenceMatcher


def overlap_ratio(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    shorter = max(1e-6, min(a[1] - a[0], b[1] - b[0]))
    return inter / shorter


def text_similarity(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    if len(a) < 40 or len(b) < 40:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def is_duplicate(cand: dict, existing: list[dict], max_overlap: float = 0.35,
                 max_text_sim: float = 0.6) -> bool:
    for e in existing:
        if overlap_ratio((cand["start_s"], cand["end_s"]), (e["start_s"], e["end_s"])) > max_overlap:
            return True
        if text_similarity(cand.get("transcript") or "", e.get("transcript") or "") > max_text_sim:
            return True
    return False


def select(cands: list[dict], existing: list[dict]) -> list[dict]:
    """Mantém os de maior nota e descarta os repetidos (entre si e com os já feitos)."""
    kept: list[dict] = []
    for c in sorted(cands, key=lambda x: -x["score"]):
        if not is_duplicate(c, existing + kept):
            kept.append(c)
    return kept
