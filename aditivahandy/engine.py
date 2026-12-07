import asyncio
import json
import math
import threading
from datetime import datetime, timedelta, timezone

from .auth import AuthError, device_flow, forget_device, saved_token
from .config import config_dir
from .gateway import RETRY_CAP, RETRY_FLOOR, GatewaySession, SessionResult
from .printers import PrinterFleet


def _retry_file():
    return config_dir() / "retry-state.json"


def load_retry_delay(now=None) -> float:
    """Segundos até a próxima tentativa. Sem arquivo ou relógio inválido, tenta agora."""
    try:
        data = json.loads(_retry_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return 0
    raw = data.get("next_retry_at") if isinstance(data, dict) else None
    if not isinstance(raw, str):
        return 0
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return 0
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    delta = (when - current).total_seconds()
    if not math.isfinite(delta) or delta <= 0:
        return 0
    return min(delta, RETRY_CAP)


def save_retry(seconds: float, reason: str) -> None:
    when = datetime.now(timezone.utc) + timedelta(seconds=max(0.0, seconds))
    path = _retry_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"next_retry_at": when.isoformat(), "reason": str(reason or "")[:80]}),
        encoding="utf-8",
    )


def clear_retry() -> None:
    try:
        _retry_file().unlink()
    except OSError:
        pass


class Engine:
    def __init__(self):
        self.fleet = PrinterFleet()
        self._lock = threading.Lock()
        self._status = "Iniciando"
        self._lines: list[str] = []
        self._pairing = {"user_code": "", "url": ""}
        self._stop = threading.Event()
        self._relink = threading.Event()
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name="handy-engine", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._stopped:
            return
        self._stopped = True
        self.fleet.stop()

    def relink(self) -> None:
        forget_device()
        clear_retry()
        self._set_pairing("", "")
        self._relink.set()
        self._set_status("Conexão encerrada. Gerando outro link.")

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "status": self._status,
                "log": list(self._lines[-12:]),
                "machines": self.fleet.rows(),
                "pairing": dict(self._pairing),
                "paired": bool(saved_token()),
            }

    def _set_status(self, text: str) -> None:
        with self._lock:
            if text == self._status:
                return
            self._status = text
            self._lines.append(text)
            del self._lines[:-40]

    def _set_pairing(self, code: str, url: str) -> None:
        with self._lock:
            self._pairing = {"user_code": code or "", "url": url or ""}

    def _run(self) -> None:
        asyncio.run(self._loop())

    async def _wait(self, task: asyncio.Task) -> bool:
        """Espera a tarefa. Devolve True se ela deve ser descartada para gerar outro link."""
        while not task.done():
            if self._stop.is_set() or self._relink.is_set():
                task.cancel()
                break
            await asyncio.sleep(0.2)
        if not task.done():
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        return self._stop.is_set() or self._relink.is_set()

    async def _pause(self, seconds: float) -> str:
        """Espera sem falar com a plataforma. Stop e novo vínculo interrompem."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        until = datetime.now().astimezone() + timedelta(seconds=seconds)
        when = until.strftime("%H:%M")
        self._set_status(f"Plataforma indisponível/desativada; próxima tentativa às {when}.")
        while not self._stop.is_set():
            if self._relink.is_set():
                return "relink"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "ready"
            await asyncio.sleep(min(1, remaining))
        return "stop"

    async def _loop(self) -> None:
        while not self._stop.is_set():
            if self._relink.is_set():
                self._relink.clear()
                forget_device()
                clear_retry()
                self._set_pairing("", "")
            delay = load_retry_delay()
            if delay > 0:
                paused = await self._pause(delay)
                if paused == "stop":
                    break
                if paused == "relink":
                    continue
            token = saved_token()
            try:
                if not token:
                    flow = asyncio.create_task(device_flow(self._set_status, self._set_pairing))
                    if await self._wait(flow):
                        continue
                    token = flow.result()
                    clear_retry()
                    continue
                session = GatewaySession(token, self.fleet, self._set_status, on_connected=clear_retry)
                connection = asyncio.create_task(session.run_once())
                if await self._wait(connection):
                    continue
                result = connection.result()
                if not isinstance(result, SessionResult):
                    result = SessionResult("retry", RETRY_FLOOR, "closed")
            except AuthError as exc:
                self._set_status(str(exc))
                result = SessionResult("retry", RETRY_FLOOR, "auth")
            except Exception:
                result = SessionResult("retry", RETRY_FLOOR, "unreachable")
            if self._stop.is_set():
                break
            if result.action == "relink":
                forget_device()
                clear_retry()
                self._set_pairing("", "")
                self._set_status("Acesso recusado. Gerando outro link.")
                continue
            wait = result.retry_after if result.retry_after > 0 else RETRY_FLOOR
            save_retry(min(RETRY_CAP, max(RETRY_FLOOR, wait)), result.reason)
