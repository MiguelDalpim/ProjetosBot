"""Cliente do Ollama (LLM local e gratuito).

Usado para (1) avaliar se um trecho é um bom corte e explicar o motivo e
(2) traduzir legendas com contexto. Se o Ollama não estiver rodando, o
sistema continua funcionando com heurísticas.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

import requests

from ..core.config import cfg

log = logging.getLogger("ia.llm")

_status_lock = threading.Lock()
_status: dict[str, Any] = {"ok": None, "checked": 0.0, "msg": ""}


def base_url() -> str:
    return str(cfg.get("ia.ollama_url", "http://localhost:11434")).rstrip("/")


def model() -> str:
    return str(cfg.get("ia.modelo_llm", "qwen2.5:7b"))


def available(force: bool = False) -> bool:
    """O Ollama está rodando e o modelo está baixado? (cache de 60 s)"""
    if not cfg.get("ia.usar_llm", True):
        return False
    with _status_lock:
        if not force and _status["ok"] is not None and time.time() - _status["checked"] < 60:
            return bool(_status["ok"])
    ok, msg = False, ""
    try:
        r = requests.get(base_url() + "/api/tags", timeout=3)
        names = [m.get("name", "") for m in r.json().get("models", [])]
        want = model()
        ok = want in names or (":" not in want and any(n.split(":")[0] == want for n in names))
        if not ok:
            msg = f"modelo '{want}' não encontrado no Ollama (rode: ollama pull {want})"
    except Exception as e:
        msg = f"Ollama indisponível ({e.__class__.__name__})"
    with _status_lock:
        if ok != _status["ok"]:
            (log.info if ok else log.warning)("LLM %s%s", "disponível" if ok else "indisponível",
                                               "" if ok else f": {msg}")
        _status.update(ok=ok, checked=time.time(), msg=msg)
    return ok


def status() -> dict:
    available()
    with _status_lock:
        return {"ok": bool(_status["ok"]), "modelo": model(), "mensagem": _status["msg"]}


def _extract_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}|\[.*\]", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def chat_json(system: str, user: str, temperature: float = 0.3, timeout: float = 180,
              num_ctx: int = 4096) -> Any:
    payload = {
        "model": model(),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "format": "json",
        "stream": False,
        "keep_alive": "30m",
        "options": {"temperature": temperature, "num_ctx": num_ctx},
    }
    r = requests.post(base_url() + "/api/chat", json=payload, timeout=timeout)
    r.raise_for_status()
    content = r.json().get("message", {}).get("content", "")
    return _extract_json(content)
