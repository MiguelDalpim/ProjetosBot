"""Barramento de eventos simples (thread-safe).

Os módulos publicam eventos (ex.: ``segmento_gravado``, ``corte_pronto``) e
quem tiver interesse se inscreve: o painel (WebSocket), o bot do Telegram e o
pipeline. Isso mantém os módulos desacoplados entre si.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from typing import Any, Callable

log = logging.getLogger("eventos")

Handler = Callable[[str, dict], None]


class EventBus:
    def __init__(self) -> None:
        self._handlers: list[tuple[str, Handler]] = []
        self._queues: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.history: deque[dict] = deque(maxlen=200)

    def subscribe(self, prefix: str, handler: Handler) -> None:
        """Chama ``handler(nome, dados)`` para eventos que começam com ``prefix`` ("" = todos)."""
        with self._lock:
            self._handlers.append((prefix, handler))

    def open_queue(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            self._queues.append(q)
        return q

    def close_queue(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._queues:
                self._queues.remove(q)

    def publish(self, name: str, **data: Any) -> None:
        event = {"evento": name, "hora": time.time(), **data}
        self.history.append(event)
        with self._lock:
            handlers = list(self._handlers)
            queues = list(self._queues)
        for prefix, h in handlers:
            if name.startswith(prefix):
                try:
                    h(name, event)
                except Exception:  # um assinante com erro não derruba os outros
                    log.exception("Erro no assinante do evento %s", name)
        for q in queues:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass


bus = EventBus()
