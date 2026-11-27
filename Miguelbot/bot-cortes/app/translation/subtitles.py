"""Geração das legendas (formato .ass, queimadas no vídeo pelo FFmpeg/libass).

* Blocos curtos (3–4 palavras), estilo "shorts", com contorno grosso.
* Sem tradução: cada bloco usa o tempo exato das palavras do Whisper.
* Com tradução: a frase traduzida é dividida em blocos distribuídos ao longo
  do tempo em que a frase original foi falada.
* Os tempos são reajustados quando silêncios são removidos do corte.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from pathlib import Path


class TimeMap:
    """Converte tempo do corte original → tempo do vídeo final (após remover silêncios)."""

    def __init__(self, keep: list[tuple[float, float]]) -> None:
        self.keep = sorted(keep)
        self.starts = [a for a, _ in self.keep]
        self.acc = []
        total = 0.0
        for a, b in self.keep:
            self.acc.append(total)
            total += b - a
        self.total = total

    def __call__(self, t: float) -> float:
        if not self.keep:
            return t
        i = bisect.bisect_right(self.starts, t) - 1
        if i < 0:
            return 0.0
        a, b = self.keep[i]
        if t <= b:
            return self.acc[i] + (t - a)
        # dentro de um trecho removido: vai para o início do próximo trecho mantido
        return self.acc[i + 1] if i + 1 < len(self.keep) else self.total


@dataclass
class Cue:
    start: float
    end: float
    text: str


def _chunk(words: list[str], n: int) -> list[list[str]]:
    out, cur = [], []
    for w in words:
        cur.append(w)
        ends_phrase = w.endswith((".", ",", "!", "?", "…", ";", ":"))
        if len(cur) >= n or (ends_phrase and len(cur) >= 2):
            out.append(cur)
            cur = []
    if cur:
        if out and len(cur) == 1 and len(out[-1]) < n + 1:
            out[-1].extend(cur)
        else:
            out.append(cur)
    return out


def build_cues(sentences: list[dict], translated: list[str] | None, words_per_block: int,
               tmap: TimeMap | None = None, clip_len: float | None = None) -> list[Cue]:
    """``sentences``: [{start, end, text, words}] com tempos relativos ao início do corte."""
    tmap = tmap or TimeMap([])
    cues: list[Cue] = []
    for k, s in enumerate(sentences):
        if translated is None and s.get("words"):
            ws = [w for w in s["words"] if w["word"].strip()]
            groups = _chunk([w["word"].strip() for w in ws], words_per_block)
            pos = 0
            for g in groups:
                first, last = ws[pos], ws[pos + len(g) - 1]
                pos += len(g)
                cues.append(Cue(tmap(first["start"]), tmap(last["end"]), " ".join(g)))
        else:
            text = translated[k] if translated is not None else s["text"]
            groups = _chunk(text.split(), words_per_block)
            if not groups:
                continue
            a, b = tmap(s["start"]), tmap(s["end"])
            total_chars = sum(len(" ".join(g)) for g in groups) or 1
            t = a
            for g in groups:
                d = (b - a) * len(" ".join(g)) / total_chars
                cues.append(Cue(t, t + d, " ".join(g)))
                t += d
    # limpa: ordem, sem sobreposição, duração mínima legível
    cues = [c for c in cues if c.end > c.start - 0.01]
    cues.sort(key=lambda c: c.start)
    limit = clip_len if clip_len is not None else (tmap.total or None)
    for i, c in enumerate(cues):
        c.start = max(0.0, c.start)
        if c.end - c.start < 0.35:
            c.end = c.start + 0.35
        if i + 1 < len(cues) and c.end > cues[i + 1].start:
            c.end = max(c.start + 0.2, cues[i + 1].start)
        if limit:
            c.end = min(c.end, limit)
    return [c for c in cues if c.end - c.start >= 0.15 and c.text.strip()]


def _ts(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def write_ass(cues: list[Cue], path: Path, width: int, height: int, font: str = "Arial Black",
              size: int = 64, uppercase: bool = True, pos_frac: float = 0.7) -> Path:
    scale = width / 1080
    fs = max(20, int(size * scale))
    outline = max(2, int(6 * scale))
    margin_v = int(height * (1 - pos_frac))
    margin_h = int(70 * scale)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Corte,{font},{fs},&H00FFFFFF,&H0000FFFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,{outline},{max(1, int(3 * scale))},2,{margin_h},{margin_h},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for c in cues:
        txt = _escape(c.text.upper() if uppercase else c.text)
        pop = r"{\fscx85\fscy85\t(0,90,\fscx100\fscy100)}"
        lines.append(f"Dialogue: 0,{_ts(c.start)},{_ts(c.end)},Corte,,0,0,0,,{pop}{txt}")
    path.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def to_srt(cues: list[Cue]) -> str:
    def f(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    return "\n".join(f"{i + 1}\n{f(c.start)} --> {f(c.end)}\n{c.text}\n" for i, c in enumerate(cues))
