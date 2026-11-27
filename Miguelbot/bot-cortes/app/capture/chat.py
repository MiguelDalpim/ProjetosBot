"""Leitura do chat da Twitch (IRC anônimo, somente leitura).

Não precisa de conta: a Twitch permite entrar como ``justinfanNNNN`` só para
ler. As mensagens vão para o banco com o segundo correspondente na linha do
tempo da gravação, e viram um dos sinais de "momento bom" (picos de chat,
KEKW, LUL, Pog...).
"""
from __future__ import annotations

import logging
import random
import socket
import threading
import time
from typing import Callable

from ..core import db

log = logging.getLogger("captura.chat")

HOST, PORT = "irc.chat.twitch.tv", 6667


def parse_privmsg(line: str) -> tuple[str, str] | None:
    """Extrai (usuário, texto) de uma linha PRIVMSG do IRC."""
    if " PRIVMSG " not in line:
        return None
    if line.startswith("@"):  # tags IRCv3
        line = line.split(" ", 1)[1] if " " in line else ""
    try:
        prefix, rest = line[1:].split(" PRIVMSG ", 1)
        user = prefix.split("!", 1)[0]
        text = rest.split(" :", 1)[1]
        return user, text.strip()
    except (IndexError, ValueError):
        return None


class ChatReader:
    def __init__(self, session_id: int, channel: str,
                 timeline: Callable[[float], float | None]) -> None:
        """``timeline(hora_real)`` devolve o segundo da sessão ou None se não estiver gravando."""
        self.session_id = session_id
        self.channel = channel.lower()
        self.timeline = timeline
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._buffer: list[tuple] = []
        self.count = 0
        self.connected = False

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name=f"chat-{self.channel}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._flush()

    def _flush(self) -> None:
        if not self._buffer:
            return
        rows, self._buffer = self._buffer, []
        with db.tx() as c:
            c.executemany("INSERT INTO chat(session_id, wall_ts, t, user, text) VALUES (?,?,?,?,?)", rows)

    def _loop(self) -> None:
        backoff = 2
        while not self._stop.is_set():
            try:
                self._session()
                backoff = 2
            except Exception as e:
                self.connected = False
                log.warning("Chat desconectado (%s); reconectando em %ss", e, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60)

    def _session(self) -> None:
        with socket.create_connection((HOST, PORT), timeout=30) as s:
            s.settimeout(1.0)
            nick = f"justinfan{random.randint(10000, 99999)}"
            s.sendall(f"PASS SCHMOOPIIE\r\nNICK {nick}\r\nJOIN #{self.channel}\r\n".encode())
            self.connected = True
            log.info("Lendo o chat de #%s", self.channel)
            buf = b""
            last_flush = time.time()
            last_rx = time.time()
            while not self._stop.is_set():
                try:
                    data = s.recv(8192)
                    if not data:
                        raise ConnectionError("conexão fechada")
                    last_rx = time.time()
                    buf += data
                except socket.timeout:
                    if time.time() - last_rx > 360:
                        raise ConnectionError("sem resposta do servidor")
                    data = b""
                while b"\r\n" in buf:
                    raw, buf = buf.split(b"\r\n", 1)
                    line = raw.decode("utf-8", "replace")
                    if line.startswith("PING"):
                        s.sendall(line.replace("PING", "PONG", 1).encode() + b"\r\n")
                        continue
                    msg = parse_privmsg(line)
                    if msg:
                        wall = time.time()
                        t = self.timeline(wall)
                        if t is not None:
                            self._buffer.append((self.session_id, wall, t, msg[0], msg[1][:500]))
                            self.count += 1
                if time.time() - last_flush > 2:
                    self._flush()
                    last_flush = time.time()
