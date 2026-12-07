"""Uma sessão de câmera por máquina, só enquanto houver quem assista."""

from __future__ import annotations

import os
import signal
import threading
import time
from pathlib import Path


_shutdown_hook = None


def register_shutdown(callback) -> None:
    global _shutdown_hook
    _shutdown_hook = callback


def shutdown_runtime() -> None:
    hook = _shutdown_hook
    if hook is not None:
        try:
            hook()
        except Exception:
            pass
    try:
        from printer_drivers import reap_camera_processes
    except Exception:
        reap_camera_processes = None
    if reap_camera_processes is not None:
        try:
            reap_camera_processes()
        except Exception:
            pass
    reap_inherited_children()


def reap_inherited_children() -> None:
    """Encerra filhos que o execv deixou neste PID. Não varre o sistema."""
    if os.name == "nt":
        return
    me = os.getpid()
    proc = Path("/proc")
    if not proc.is_dir():
        return
    children = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        if ppid == me:
            children.append(pid)
    for pid in children:
        _signal_pid(pid, signal.SIGTERM)
    if children:
        time.sleep(0.5)
    for pid in children:
        _signal_pid(pid, signal.SIGKILL)


def _signal_pid(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass


class _Feed:
    def __init__(self):
        self.lock = threading.Lock()
        self.tokens: set[str] = set()
        self.running = False
        self.grace_at = 0.0


class CameraHub:
    """Conta consumidores por máquina. Zero consumidores param o decoder após a folga."""

    def __init__(self, start, stop, grace: float = 8.0):
        self._start = start
        self._stop = stop
        self._grace = grace
        self._guard = threading.Lock()
        self._feeds: dict[str, _Feed] = {}
        self._closed = False
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._grace_loop, name="handy-cameras", daemon=True)
        self._thread.start()

    def _feed(self, machine_id: str) -> _Feed:
        with self._guard:
            feed = self._feeds.get(machine_id)
            if feed is None:
                feed = _Feed()
                self._feeds[machine_id] = feed
            return feed

    def acquire(self, machine_id: str, token: str) -> None:
        if not machine_id or not token or self._closed:
            return
        feed = self._feed(machine_id)
        with feed.lock:
            if self._closed:
                return
            feed.tokens.add(token)
            feed.grace_at = 0.0
            if feed.running:
                return
            if self._start(machine_id):
                feed.running = True

    def release(self, machine_id: str, token: str) -> None:
        feed = self._feeds.get(machine_id)
        if feed is None:
            return
        with feed.lock:
            if token not in feed.tokens:
                return
            feed.tokens.discard(token)
            if feed.tokens or not feed.running:
                return
            feed.grace_at = time.monotonic() + self._grace
        self._wake.set()

    def replace_platform(self, machine_ids: set[str]) -> None:
        """Aplica só a diferença. Repetir a mesma lista não cria outro decoder."""
        wanted = {str(item) for item in machine_ids if str(item)}
        current = []
        with self._guard:
            feeds = list(self._feeds.items())
        for machine_id, feed in feeds:
            with feed.lock:
                if "platform" in feed.tokens:
                    current.append(machine_id)
        for machine_id in current:
            if machine_id not in wanted:
                self.release(machine_id, "platform")
        for machine_id in wanted:
            self.acquire(machine_id, "platform")

    def mark_stopped(self, machine_id: str) -> None:
        feed = self._feeds.get(machine_id)
        if feed is None:
            return
        with feed.lock:
            feed.running = False

    def sync(self) -> None:
        """Sobe de novo quem já tem consumidor e ficou sem decoder, por exemplo após o snapshot."""
        with self._guard:
            feeds = list(self._feeds.items())
        for machine_id, feed in feeds:
            with feed.lock:
                if self._closed or not feed.tokens or feed.running:
                    continue
                feed.grace_at = 0.0
                if self._start(machine_id):
                    feed.running = True

    def close(self) -> None:
        self._closed = True
        self._wake.set()
        with self._guard:
            feeds = list(self._feeds.items())
        for machine_id, feed in feeds:
            with feed.lock:
                feed.tokens.clear()
                was_running = feed.running
                feed.running = False
                feed.grace_at = 0.0
                if not was_running:
                    continue
                try:
                    self._stop(machine_id)
                except Exception:
                    pass

    def _grace_loop(self) -> None:
        while not self._closed:
            self._wake.wait(0.25)
            self._wake.clear()
            if self._closed:
                return
            now = time.monotonic()
            with self._guard:
                feeds = list(self._feeds.items())
            for machine_id, feed in feeds:
                with feed.lock:
                    if self._closed or feed.tokens or not feed.running:
                        continue
                    if not feed.grace_at or now < feed.grace_at:
                        continue
                    feed.grace_at = 0.0
                    feed.running = False
                    try:
                        self._stop(machine_id)
                    except Exception:
                        pass
