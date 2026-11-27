"""Cliente mínimo da Bot API do Telegram (HTTP puro, sem dependências extras)."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("telegram.api")


class TelegramError(RuntimeError):
    pass


class TelegramAPI:
    def __init__(self, token: str, base: str = "https://api.telegram.org") -> None:
        self.url = f"{base}/bot{token}/"
        self.http = requests.Session()

    def call(self, method: str, files: dict | None = None, http_timeout: float = 60,
             **params: Any) -> Any:
        data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                for k, v in params.items() if v is not None}
        for attempt in range(4):
            try:
                r = self.http.post(self.url + method, data=data, files=files, timeout=http_timeout)
                body = r.json()
            except (requests.RequestException, ValueError) as e:
                if attempt == 3:
                    raise TelegramError(f"{method}: {e}") from e
                time.sleep(2 * (attempt + 1))
                if files:  # reabre os arquivos para reenviar
                    for f in files.values():
                        if hasattr(f[1], "seek"):
                            f[1].seek(0)
                continue
            if body.get("ok"):
                return body.get("result")
            retry = (body.get("parameters") or {}).get("retry_after")
            if r.status_code == 429 and retry:
                log.warning("Telegram pediu para aguardar %ss", retry)
                time.sleep(float(retry) + 1)
                continue
            raise TelegramError(f"{method}: {body.get('description', r.status_code)}")
        raise TelegramError(f"{method}: falhou após várias tentativas")

    # ------------------------------------------------------------ atalhos
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        return self.call("getUpdates", http_timeout=timeout + 15, offset=offset, timeout=timeout,
                         allowed_updates=["message", "callback_query"])

    def send_message(self, chat_id: int | str, text: str, markup: dict | None = None,
                     html: bool = True) -> dict:
        return self.call("sendMessage", chat_id=chat_id, text=text[:4096],
                         parse_mode="HTML" if html else None, reply_markup=markup,
                         disable_web_page_preview=True)

    def send_video(self, chat_id: int | str, path: Path, caption: str, duration: int,
                   width: int, height: int, thumb: Path | None = None,
                   markup: dict | None = None) -> dict:
        with path.open("rb") as fv:
            files: dict = {"video": (path.name, fv, "video/mp4")}
            th = thumb.open("rb") if thumb and thumb.exists() else None
            try:
                if th:
                    files["thumbnail"] = (thumb.name, th, "image/jpeg")  # type: ignore[union-attr]
                return self.call("sendVideo", files=files, http_timeout=600, chat_id=chat_id,
                                 caption=caption[:1024], parse_mode="HTML", duration=duration,
                                 width=width, height=height, supports_streaming="true",
                                 thumbnail="attach://thumbnail" if th else None,
                                 reply_markup=markup)
            finally:
                if th:
                    th.close()

    def answer_callback(self, cb_id: str, text: str = "") -> None:
        try:
            self.call("answerCallbackQuery", callback_query_id=cb_id, text=text[:200])
        except TelegramError:
            pass

    def edit_markup(self, chat_id: int | str, message_id: int, markup: dict | None) -> None:
        try:
            self.call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                      reply_markup=markup or {"inline_keyboard": []})
        except TelegramError:
            pass

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in commands])
