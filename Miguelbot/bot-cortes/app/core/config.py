"""Configuração: config/settings.yaml + ajustes salvos pelo painel/Telegram + .env.

Uso:
    from app.core.config import cfg
    cfg.get("ia.nota_minima")
    cfg.set("ia.nota_minima", 70)      # salva no banco e vale na hora
    cfg.secret("TELEGRAM_BOT_TOKEN")
"""
from __future__ import annotations

import copy
import logging
import os
import threading
from typing import Any

import yaml

from . import db, paths

log = logging.getLogger("config")

_PREFIX = "cfg:"

# Ajustes que podem ser alterados pelo painel e pelo Telegram (com tipo esperado)
EDITABLE: dict[str, type] = {
    "streamers_autorizados": list,
    "captura.modo": str,
    "captura.qualidade": str,
    "captura.tela.fonte": str,
    "captura.tela.dispositivo_audio": str,
    "chat.ativo": bool,
    "transcricao.modelo": str,
    "transcricao.idioma": str,
    "ia.usar_llm": bool,
    "ia.modelo_llm": str,
    "ia.nota_minima": int,
    "ia.max_cortes_por_hora": int,
    "cortes.duracoes_ativas": list,
    "cortes.remover_silencios": bool,
    "cortes.zoom": bool,
    "legendas.ativo": bool,
    "legendas.traduzir_para": str,
    "legendas.maiusculas": bool,
    "telegram.envio_automatico": bool,
    "monitor.ativo": bool,
    "monitor.canais_extras": list,
    "monitor.gravar_automaticamente": list,
}


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(paths.ENV_FILE)
    except ImportError:  # leitura manual simples
        if paths.ENV_FILE.exists():
            for line in paths.ENV_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def normalize_channel(name: str) -> str:
    """'@Canal', 'https://www.twitch.tv/Canal', ' canal ' → 'canal'"""
    n = str(name or "").strip().strip('"').strip("'").lower()
    if "twitch.tv/" in n:
        n = n.split("twitch.tv/", 1)[1]
    n = n.split("/")[0].split("?")[0].lstrip("@").strip()
    return n


def _dig(d: dict, dotted: str) -> Any:
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise KeyError(dotted)
        cur = cur[part]
    return cur


def _put(d: dict, dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = d
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


def coerce(key: str, value: Any) -> Any:
    """Converte texto vindo do Telegram/painel para o tipo certo."""
    kind = EDITABLE.get(key)
    if kind is None:
        raise KeyError(f"Ajuste '{key}' não pode ser alterado")
    if kind is bool:
        if isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in ("1", "true", "sim", "s", "on", "ligado", "yes"):
            return True
        if s in ("0", "false", "nao", "não", "n", "off", "desligado", "no"):
            return False
        raise ValueError("Use sim/não")
    if kind is int:
        return int(value)
    if kind is list:
        if isinstance(value, list):
            items = value
        else:
            items = [x.strip() for x in str(value).replace(";", ",").split(",") if x.strip()]
        if key == "cortes.duracoes_ativas":
            items = [int(x) for x in items]
            if not items or any(x < 10 or x > 180 for x in items):
                raise ValueError("Durações devem estar entre 10 e 180 segundos")
        if key in ("streamers_autorizados", "monitor.canais_extras", "monitor.gravar_automaticamente"):
            items = [normalize_channel(x) for x in items if normalize_channel(x)]
        return items
    return str(value)


class Config:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._base: dict = {}
        self.reload()

    def reload(self) -> None:
        _load_env()
        with self._lock:
            self._mtime = paths.CONFIG_FILE.stat().st_mtime if paths.CONFIG_FILE.exists() else 0.0
            if not paths.CONFIG_FILE.exists():
                log.warning("Arquivo %s não encontrado; usando padrões vazios", paths.CONFIG_FILE)
                self._base = {}
                return
            try:
                # utf-8-sig: aceita arquivo salvo pelo Bloco de Notas com BOM
                loaded = yaml.safe_load(paths.CONFIG_FILE.read_text(encoding="utf-8-sig")) or {}
                if not isinstance(loaded, dict):
                    raise ValueError("o arquivo não está no formato chave: valor")
                self._base = loaded
            except Exception as e:
                log.error("Erro em config/settings.yaml (%s). Confira a indentação: use espaços, "
                          "não TAB. Mantendo a configuração anterior.", e)
                self._base = getattr(self, "_base", {}) or {}

    def _maybe_reload(self) -> None:
        """Relê o settings.yaml se ele foi editado com o programa aberto."""
        try:
            m = paths.CONFIG_FILE.stat().st_mtime
        except OSError:
            return
        if m != getattr(self, "_mtime", None):
            log.info("config/settings.yaml alterado — recarregando")
            self.reload()

    def data(self) -> dict:
        """Configuração efetiva (arquivo + ajustes do banco)."""
        self._maybe_reload()
        with self._lock:
            merged = copy.deepcopy(self._base)
        file_streamers = list(merged.get("streamers_autorizados") or [])
        for key, value in db.all_settings().items():
            if key.startswith(_PREFIX):
                _put(merged, key[len(_PREFIX):], value)
        # streamers: soma o que está no arquivo com o que foi adicionado pelo painel/Telegram
        names: list[str] = []
        for c in file_streamers + list(merged.get("streamers_autorizados") or []):
            n = normalize_channel(str(c))
            if n and n not in names:
                names.append(n)
        merged["streamers_autorizados"] = names
        return merged

    def get(self, dotted: str, default: Any = None) -> Any:
        try:
            return _dig(self.data(), dotted)
        except KeyError:
            return default

    def set(self, dotted: str, value: Any) -> Any:
        value = coerce(dotted, value) if dotted in EDITABLE else value
        db.set_setting(_PREFIX + dotted, value)
        log.info("Ajuste alterado: %s = %r", dotted, value)
        return value

    def streamer(self, channel: str) -> dict:
        base = (self.get("streamers", {}) or {}).get(channel.lower(), {}) or {}
        over = db.get_setting(f"streamer:{channel.lower()}", {}) or {}
        out = {"layout": "auto", "cam": None, "game_focus_x": 0.5}
        out.update(base)
        out.update(over)
        return out

    def set_streamer(self, channel: str, **values: Any) -> dict:
        cur = db.get_setting(f"streamer:{channel.lower()}", {}) or {}
        cur.update(values)
        db.set_setting(f"streamer:{channel.lower()}", cur)
        return self.streamer(channel)

    def is_authorized(self, channel: str) -> bool:
        return normalize_channel(channel) in (self.get("streamers_autorizados") or [])

    @staticmethod
    def secret(name: str, default: str = "") -> str:
        return os.environ.get(name, default).strip()


cfg = Config()
