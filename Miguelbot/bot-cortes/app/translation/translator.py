"""Tradução das falas para português do Brasil (LLM local, com contexto).

As frases do corte são enviadas juntas, numeradas, para o modelo entender a
situação inteira e evitar tradução literal (gírias, piadas, xingamentos
leves, termos de jogo).
"""
from __future__ import annotations

import logging

from ..ai import llm

log = logging.getLogger("traducao")

LANG_NAMES = {"pt": "português do Brasil", "en": "inglês", "es": "espanhol", "fr": "francês",
              "de": "alemão", "it": "italiano", "ru": "russo", "ja": "japonês", "ko": "coreano",
              "zh": "chinês", "pl": "polonês", "tr": "turco", "ar": "árabe"}

SYSTEM = """Você é tradutor de legendas de vídeos curtos de lives (gamer/streamer).
Traduza cada linha para {dst}, de forma natural e falada, como um brasileiro jovem diria.
Preserve o sentido, o humor, as gírias (adapte para gírias brasileiras equivalentes) e o tom.
Não traduza nomes próprios, nicks, nomes de jogos, personagens e itens de jogo conhecidos.
Mantenha cada linha curta e com o mesmo número de linhas da entrada.
Responda SOMENTE com JSON: {{"linhas": ["tradução 1", "tradução 2", ...]}}"""


def needs_translation(src: str | None, dst: str) -> bool:
    if not src or src == "auto":
        return False
    return src.split("-")[0].lower() != dst.split("-")[0].lower()


def translate_lines(lines: list[str], src: str | None, dst: str = "pt",
                    context: str = "") -> tuple[list[str], bool]:
    """Devolve (linhas_traduzidas, traduziu?). Em caso de falha devolve as originais."""
    if not lines or not needs_translation(src, dst):
        return lines, False
    if not llm.available():
        log.warning("Tradução indisponível (Ollama desligado): legendas ficarão no idioma original")
        return lines, False
    dst_name = LANG_NAMES.get(dst, dst)
    src_name = LANG_NAMES.get(src or "", src or "idioma original")
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(lines))
    user = (f"Idioma original: {src_name}. Total de linhas: {len(lines)}.\n"
            + (f"Contexto: {context}\n" if context else "") + f"\nLINHAS:\n{numbered}")
    for attempt in range(2):
        try:
            out = llm.chat_json(SYSTEM.format(dst=dst_name), user, temperature=0.2)
            res = out.get("linhas") if isinstance(out, dict) else out
            if isinstance(res, list) and len(res) == len(lines):
                return [str(x).strip() or o for x, o in zip(res, lines)], True
            log.warning("Tradução voltou com %s linhas (esperado %s); tentando de novo",
                        len(res) if isinstance(res, list) else "?", len(lines))
        except Exception as e:
            log.warning("Falha na tradução (tentativa %d): %s", attempt + 1, e)
    # último recurso: linha a linha
    out_lines, ok = [], True
    for line in lines:
        try:
            r = llm.chat_json(SYSTEM.format(dst=dst_name), f"Idioma original: {src_name}.\nLINHAS:\n1. {line}")
            res = r.get("linhas") if isinstance(r, dict) else r
            out_lines.append(str(res[0]).strip() if res else line)
        except Exception:
            out_lines.append(line)
            ok = False
    return out_lines, ok
