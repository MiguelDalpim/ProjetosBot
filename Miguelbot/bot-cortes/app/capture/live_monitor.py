"""Monitor de lives: avisa quando um streamer entra ao vivo (API oficial da Twitch).

Precisa de TWITCH_CLIENT_ID e TWITCH_CLIENT_SECRET no .env (app grátis em
dev.twitch.tv/console). A cada ``monitor.intervalo_s`` consulta todos os
canais monitorados de uma vez e publica o evento ``live_online`` quando um
deles começa uma live (uma vez por live), com espectadores, jogo e título.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from ..core import db
from ..core.config import cfg, normalize_channel
from ..core.events import bus

log = logging.getLogger("captura.monitor")

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API = "https://api.twitch.tv/helix"


class TwitchAPIError(RuntimeError):
    pass


class TwitchHelix:
    def __init__(self, client_id: str, client_secret: str, base: str = API, token_url: str = TOKEN_URL) -> None:
        self.client_id, self.client_secret = client_id, client_secret
        self.base, self.token_url = base, token_url
        self._token = ""
        self._expires = 0.0
        self.http = requests.Session()

    def _get_token(self, force: bool = False) -> str:
        if self._token and not force and time.time() < self._expires - 300:
            return self._token
        r = self.http.post(self.token_url, data={"client_id": self.client_id, "client_secret": self.client_secret,
                                                 "grant_type": "client_credentials"}, timeout=20)
        if r.status_code != 200:
            raise TwitchAPIError(f"Twitch recusou as credenciais ({r.status_code}): confira TWITCH_CLIENT_ID "
                                 f"e TWITCH_CLIENT_SECRET no .env")
        body = r.json()
        self._token = body["access_token"]
        self._expires = time.time() + float(body.get("expires_in", 3600))
        return self._token

    def get(self, path: str, params: list[tuple[str, str]]) -> dict:
        for attempt in range(2):
            headers = {"Client-Id": self.client_id, "Authorization": f"Bearer {self._get_token(attempt > 0)}"}
            r = self.http.get(f"{self.base}/{path}", params=params, headers=headers, timeout=20)
            if r.status_code == 401 and attempt == 0:
                continue                                   # token vencido: pega outro
            if r.status_code != 200:
                raise TwitchAPIError(f"Twitch API {path}: {r.status_code} {r.text[:200]}")
            return r.json()
        raise TwitchAPIError("Twitch API: não autorizado")

    def live_streams(self, logins: list[str]) -> dict[str, dict]:
        """{login: dados da live} só para quem está ao vivo agora."""
        out: dict[str, dict] = {}
        for i in range(0, len(logins), 100):
            chunk = logins[i:i + 100]
            data = self.get("streams", [("user_login", c) for c in chunk] + [("first", "100")])
            for s in data.get("data", []):
                if s.get("type") == "live":
                    out[s["user_login"].lower()] = s
        return out


def watched_channels() -> list[str]:
    names: list[str] = []
    for c in list(cfg.get("streamers_autorizados") or []) + list(cfg.get("monitor.canais_extras") or []):
        n = normalize_channel(str(c))
        if n and n not in names:
            names.append(n)
    return names


class LiveMonitor:
    def __init__(self, api: TwitchHelix | None = None) -> None:
        cid, sec = cfg.secret("TWITCH_CLIENT_ID"), cfg.secret("TWITCH_CLIENT_SECRET")
        self.api = api or (TwitchHelix(cid, sec) if cid and sec else None)
        self.live: dict[str, dict] = {}          # quem está ao vivo agora
        self.last_check = 0.0
        self.last_error = ""
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def configured(self) -> bool:
        return self.api is not None

    def start(self) -> None:
        if not self.configured:
            log.info("Aviso de live desligado: coloque TWITCH_CLIENT_ID e TWITCH_CLIENT_SECRET no .env")
            return
        if not cfg.get("monitor.ativo", True):
            log.info("Aviso de live desativado (monitor.ativo)")
            return
        self._thread = threading.Thread(target=self._loop, name="monitor-lives", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def check_now(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll()
                self.last_error = ""
            except Exception as e:
                self.last_error = str(e)[:300]
                log.warning("Monitor de lives: %s", e)
            self._wake.wait(max(30, int(cfg.get("monitor.intervalo_s", 120))))
            self._wake.clear()

    def poll(self) -> list[dict]:
        """Consulta a Twitch; devolve as lives que ACABARAM de começar."""
        assert self.api
        chans = watched_channels()
        live = self.api.live_streams(chans) if chans else {}
        self.last_check = time.time()
        started = []
        for login, s in live.items():
            stream_id = str(s.get("id"))
            key = f"live_avisada:{login}"
            if db.get_setting(key) == stream_id:          # já avisado desta live (sobrevive a reinício)
                continue
            db.set_setting(key, stream_id)
            info = self._info(s)
            started.append(info)
            log.info("%s entrou ao vivo (%s espectadores, %s)", login, info["espectadores"], info["jogo"])
            bus.publish("live_online", **info)
            if login in [normalize_channel(c) for c in (cfg.get("monitor.gravar_automaticamente") or [])] \
                    and cfg.is_authorized(login):
                bus.publish("live_gravar_auto", canal=login)
        for login in set(self.live) - set(live):
            log.info("%s encerrou a live", login)
            bus.publish("live_offline", canal=login)
        self.live = {k: self._info(v) for k, v in live.items()}
        return started

    @staticmethod
    def _info(s: dict[str, Any]) -> dict:
        login = s["user_login"].lower()
        return {"canal": login, "nome": s.get("user_name") or login,
                "espectadores": int(s.get("viewer_count") or 0), "jogo": s.get("game_name") or "",
                "titulo": s.get("title") or "", "inicio": s.get("started_at") or "",
                "autorizado": cfg.is_authorized(login)}

    def status(self) -> dict:
        return {"configurado": self.configured, "ativo": bool(self._thread and self._thread.is_alive()),
                "ultima_verificacao": self.last_check, "erro": self.last_error,
                "ao_vivo": sorted(self.live.values(), key=lambda x: -x["espectadores"]),
                "monitorados": watched_channels()}
