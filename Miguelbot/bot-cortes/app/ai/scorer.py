"""Avaliação de cada momento candidato (LLM local ou heurística)."""
from __future__ import annotations

import logging
import re

from . import llm

log = logging.getLogger("ia.avaliacao")

CATEGORIAS = ["engracado", "reacao_inesperada", "grito_comemoracao", "surpresa", "discussao",
              "jogada_impressionante", "emocionante", "frase_marcante", "interacao_chat", "outro"]

NOMES_CATEGORIA = {
    "engracado": "Momento engraçado", "reacao_inesperada": "Reação inesperada",
    "grito_comemoracao": "Grito / comemoração", "surpresa": "Surpresa",
    "discussao": "Discussão interessante", "jogada_impressionante": "Jogada impressionante",
    "emocionante": "Momento emocionante", "frase_marcante": "Frase marcante",
    "interacao_chat": "Interação com o chat", "outro": "Destaque",
}

SYSTEM = """Você é um editor experiente de cortes virais de lives da Twitch para TikTok, YouTube Shorts e Reels.
Recebe a transcrição de um trecho de live (com tempos em segundos relativos ao pico de empolgação, que é 0),
mensagens do chat e medidas de áudio/chat/vídeo. Avalie o potencial viral do trecho como vídeo curto.
Seja exigente: conversa comum, silêncio, leitura de doação sem graça ou trecho sem contexto recebem nota baixa.
Responda SOMENTE com JSON no formato:
{"nota": 0-100, "categoria": "<uma de: %s>",
 "motivo": "por que este momento foi escolhido (1 frase, português do Brasil)",
 "descricao": "o que acontece no trecho (1-2 frases, português do Brasil)",
 "titulo": "título curto e chamativo para o vídeo, em português, sem hashtags",
 "inicio": <segundo relativo onde o corte deve começar para ter contexto, ex. -20>,
 "fim": <segundo relativo onde a situação termina naturalmente, ex. 15>}""" % ", ".join(CATEGORIAS)

# Expressões que costumam indicar momento forte (várias línguas)
_HOT = [
    r"\bno way\b", r"\boh my god\b", r"\bomg\b", r"\bwhat the\b", r"\bwtf\b", r"\blet'?s go+\b",
    r"\bholy\b", r"\bbro\b", r"\bdude\b", r"\bare you serious\b", r"\bi can'?t believe\b",
    r"\bnão acredito\b", r"\bmeu deus\b", r"\bvamo+\b", r"\bcaraca\b", r"\bnossa\b", r"\bmano\b",
    r"\bque isso\b", r"\bdios mío\b", r"\bno puede ser\b", r"\bvamos\b", r"\bmadre mía\b", r"\bqué\b",
]
_LAUGH = re.compile(r"\b(ha){2,}|\b(ja){2,}|\bk{3,}|\blol\b|\blmao\b", re.I)


def _heuristic(text: str, sig: dict) -> dict:
    t = text.lower()
    hot = sum(1 for p in _HOT if re.search(p, t))
    laughs = len(_LAUGH.findall(t))
    excl = text.count("!")
    quest = text.count("?")
    speech = min(1.0, 0.15 * hot + 0.2 * laughs + 0.05 * excl + 0.02 * quest + 0.4 * sig.get("fala", 0))
    nota = round(100 * min(1.0, 0.55 * speech + 0.45 * max(sig.get("audio", 0), sig.get("chat", 0))))
    if sig.get("chat", 0) > 0.6 and laughs:
        cat = "engracado"
    elif laughs:
        cat = "engracado"
    elif sig.get("audio", 0) > 0.7:
        cat = "grito_comemoracao"
    elif sig.get("chat", 0) > 0.6:
        cat = "interacao_chat"
    elif sig.get("visual", 0) > 0.6:
        cat = "jogada_impressionante"
    elif hot:
        cat = "surpresa"
    else:
        cat = "outro"
    partes = []
    if sig.get("audio", 0) > 0.5:
        partes.append("pico de voz/áudio")
    if sig.get("chat", 0) > 0.5:
        partes.append("chat explodiu")
    if laughs:
        partes.append("risadas")
    if hot:
        partes.append("reação forte na fala")
    if sig.get("visual", 0) > 0.5:
        partes.append("muita ação na tela")
    motivo = ("Selecionado por: " + ", ".join(partes)) if partes else "Pico de empolgação na live"
    trecho = text.strip().replace("\n", " ")
    return {"nota": nota, "categoria": cat, "motivo": motivo,
            "descricao": (trecho[:160] + "…") if len(trecho) > 160 else (trecho or "Trecho sem fala"),
            "titulo": NOMES_CATEGORIA[cat], "inicio": None, "fim": None, "fonte": "heuristica"}


def evaluate(context_lines: list[tuple[float, str]], chat_lines: list[str], sig: dict,
             streamer: str, language: str | None) -> dict:
    """``context_lines``: [(tempo_relativo, texto)], ``sig``: sinais 0–1 no pico."""
    text = "\n".join(t for _, t in context_lines)
    if not llm.available():
        return _heuristic(text, sig)
    transcript = "\n".join(f"[{rel:+.1f}s] {line}" for rel, line in context_lines) or "(sem fala)"
    chat = "\n".join(chat_lines[:40]) or "(sem mensagens)"
    user = (f"Streamer: {streamer}\nIdioma falado: {language or 'desconhecido'}\n"
            f"Medidas no pico (0 a 1): áudio={sig.get('audio', 0):.2f}, chat={sig.get('chat', 0):.2f}, "
            f"fala={sig.get('fala', 0):.2f}, visual={sig.get('visual', 0):.2f}\n\n"
            f"TRANSCRIÇÃO:\n{transcript}\n\nCHAT (amostra perto do pico):\n{chat}")
    try:
        out = llm.chat_json(SYSTEM, user)
        nota = float(out.get("nota", 0))
        cat = str(out.get("categoria", "outro")).strip().lower()
        if cat not in CATEGORIAS:
            cat = "outro"

        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        return {"nota": max(0.0, min(100.0, nota)), "categoria": cat,
                "motivo": str(out.get("motivo", "")).strip()[:300] or "Escolhido pela IA",
                "descricao": str(out.get("descricao", "")).strip()[:500],
                "titulo": str(out.get("titulo", "")).strip()[:100] or NOMES_CATEGORIA[cat],
                "inicio": num(out.get("inicio")), "fim": num(out.get("fim")), "fonte": "llm"}
    except Exception as e:
        log.warning("LLM falhou ao avaliar o trecho (%s); usando heurística", e)
        return _heuristic(text, sig)
