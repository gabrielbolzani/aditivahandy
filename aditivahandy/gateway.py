import asyncio
import base64
import json
import math
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import psutil
import websockets

from . import APP_VERSION, alexa
from .config import ANON_KEY, WSS
from .printers import PrinterFleet
from .protocol import envelope
from .ups import EnergyMonitor

RETRY_FLOOR = 1800
RETRY_CAP = 24 * 3600


class SessionResult:
    def __init__(self, action: str, retry_after: float = 0, reason: str = ""):
        self.action = action
        self.retry_after = retry_after
        self.reason = reason


def _positive_seconds(number: float) -> float | None:
    if not math.isfinite(number) or number <= 0:
        return None
    return min(number, RETRY_CAP)


def parse_retry_after(value, now=None) -> float | None:
    """Segundos ou data HTTP. NaN, negativo, zero e data inválida não valem."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _positive_seconds(float(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return _positive_seconds(float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return _positive_seconds((when - current).total_seconds())


def enforce_retry(value, now=None) -> float:
    parsed = parse_retry_after(value, now=now)
    if parsed is None:
        return RETRY_FLOOR
    return min(RETRY_CAP, max(RETRY_FLOOR, parsed))


def _header(headers, name: str):
    if headers is None:
        return None
    wanted = name.lower()
    try:
        return headers[name]
    except Exception:
        pass
    getter = getattr(headers, "get", None)
    if callable(getter):
        found = getter(name) or getter(wanted)
        if found:
            return found
    try:
        for key, item in headers.items():
            if str(key).lower() == wanted:
                return item
    except Exception:
        return None
    return None


def _body_retry(body):
    if not isinstance(body, (bytes, bytearray, str)):
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data.get("retry_after")


def _response_parts(exc):
    response = getattr(exc, "response", None)
    if response is None:
        return None, None, None
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(response, "status", None)
    return status, getattr(response, "headers", None), getattr(response, "body", None)


def classify_disconnect(exc) -> SessionResult:
    status, headers, body = _response_parts(exc)
    if status in (401, 403):
        return SessionResult("relink", 0, "relink")
    retry = _header(headers, "Retry-After")
    if retry is None:
        retry = _body_retry(body)
    reason = "handy_disabled" if status == 503 else "unreachable"
    return SessionResult("retry", enforce_retry(retry), reason)


def classify_close(exc) -> SessionResult:
    received = getattr(exc, "rcvd", None)
    code = getattr(received, "code", None)
    reason = getattr(received, "reason", "") or ""
    if isinstance(reason, bytes):
        reason = reason.decode("utf-8", "replace")
    if code == 4001:
        return SessionResult("relink", 0, "relink")
    if code == 4003 or reason == "handy_disabled":
        return SessionResult("retry", RETRY_FLOOR, "handy_disabled")
    return SessionResult("retry", RETRY_FLOOR, "closed")


_HANDSHAKE_ERRORS = tuple(
    item
    for item in (
        getattr(websockets.exceptions, "InvalidStatus", None),
        getattr(websockets.exceptions, "InvalidStatusCode", None),
        getattr(websockets.exceptions, "InvalidHandshake", None),
        getattr(websockets.exceptions, "InvalidURI", None),
        getattr(websockets.exceptions, "InvalidProxyMessage", None),
        getattr(websockets.exceptions, "InvalidProxyStatus", None),
    )
    if isinstance(item, type)
)


class GatewaySession:
    def __init__(self, refresh_token: str, fleet: PrinterFleet, on_status, on_connected=None):
        self.refresh_token = refresh_token
        self.fleet = fleet
        self.energy = EnergyMonitor()
        self.on_status = on_status
        self.on_connected = on_connected
        self.device_label = ""
        self.device_id = ""
        self._captures: set[asyncio.Task] = set()
        self._capture_ids: set[str] = set()
        self._capture_locks: dict[str, asyncio.Lock] = {}

    async def run_once(self) -> SessionResult:
        """Conecta, autentica e fica no ar até a conexão cair."""
        self.fleet.watch_cameras([])
        self.on_status("Conectando à plataforma…")
        try:
            return await self._run_socket()
        except asyncio.CancelledError:
            self.fleet.watch_cameras([])
            raise
        except websockets.exceptions.ConnectionClosed as exc:
            self.fleet.watch_cameras([])
            return classify_close(exc)
        except _HANDSHAKE_ERRORS as exc:
            self.fleet.watch_cameras([])
            return classify_disconnect(exc)
        except (OSError, TimeoutError, asyncio.TimeoutError):
            self.fleet.watch_cameras([])
            return SessionResult("retry", RETRY_FLOOR, "unreachable")

    async def _run_socket(self) -> SessionResult:
        async with websockets.connect(
            WSS,
            additional_headers={"apikey": ANON_KEY},
            ping_interval=None,
            open_timeout=20,
            max_size=4_000_000,
        ) as ws:
            authed = asyncio.Event()
            outcome = SessionResult("retry", RETRY_FLOOR, "closed")
            send_lock = asyncio.Lock()

            async def send(message_type: str, payload: dict | None = None) -> None:
                async with send_lock:
                    await ws.send(json.dumps(envelope(message_type, payload)))

            await send("auth", {"refresh_token": self.refresh_token})

            async def reader():
                nonlocal outcome
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    try:
                        message = json.loads(raw)
                    except ValueError:
                        continue
                    message_type = message.get("type")
                    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}

                    if message_type == "auth.required":
                        await send("auth", {"refresh_token": self.refresh_token})
                    elif message_type == "auth.ok":
                        self.device_label = str(payload.get("nickname") or "")
                        self.device_id = str(payload.get("device_id") or "")
                        if self.on_connected:
                            self.on_connected()
                        authed.set()
                        self.on_status("Conectado. Recebendo as máquinas da conta.")
                    elif message_type == "auth.error":
                        reason = str(payload.get("reason") or "")
                        if reason == "handy_disabled":
                            self.fleet.watch_cameras([])
                            outcome = SessionResult(
                                "retry",
                                enforce_retry(payload.get("retry_after")),
                                "handy_disabled",
                            )
                            await ws.close(code=4003, reason="handy_disabled")
                            return
                        outcome = SessionResult("relink", 0, "relink")
                        await ws.close(code=4001)
                        return
                    elif message_type == "ping":
                        await send("pong", {"t": payload.get("t")})
                    elif message_type == "config.snapshot":
                        printers = payload.get("printers") if isinstance(payload.get("printers"), list) else []
                        energy = payload.get("energy") if isinstance(payload.get("energy"), list) else []
                        self.fleet.apply_snapshot(printers)
                        self.energy.configure([
                            device for device in energy
                            if isinstance(device, dict) and self._owns(device.get("handy_device_id"))
                        ])
                        self.on_status(f"Conectado. {len(printers)} máquina(s) liberada(s) pela plataforma.")
                    elif message_type == "camera.watch":
                        machines = payload.get("machines")
                        self.fleet.watch_cameras(machines if isinstance(machines, list) else [])
                    elif message_type == "camera.capture":
                        self._schedule_capture(send, payload)
                    elif message_type == "command.request":
                        await self._run_command(send, payload)
                    elif message_type == "error":
                        reason = payload.get("reason") or message_type
                        self.on_status(f"A plataforma recusou um envio: {reason}")

            async def publisher():
                await authed.wait()
                loop = asyncio.get_running_loop()
                next_config = loop.time() + 60
                next_telemetry = loop.time()
                next_health = loop.time() + 5
                next_energy = loop.time() + 2
                sent_state: dict[str, str] = {}
                last_telemetry = 0.0
                while True:
                    now = loop.time()
                    if now >= next_config:
                        await send("config.get", {})
                        next_config = now + 60
                    states = self.fleet.snapshot_states()
                    changed = states != sent_state
                    if now >= next_telemetry or (changed and now - last_telemetry >= 3):
                        items = self.fleet.collect_telemetry()
                        if items:
                            await send("printer.telemetry.batch", {"items": items})
                            self.fleet.commit_usage()
                        sent_state = states
                        last_telemetry = now
                        active = any(state in {"printing", "paused", "running"} for state in states.values())
                        next_telemetry = now + (3 if active else 60)
                    media = await asyncio.to_thread(self.fleet.collect_media)
                    for message_type, payload in media:
                        await send(message_type, payload)
                    if now >= next_health:
                        await send("handy.health", _health())
                        next_health = now + 120
                    if now >= next_energy:
                        readings = await asyncio.to_thread(self.energy.collect)
                        for reading in readings:
                            await send("energy.reading", reading)
                        next_energy = now + 30
                    await asyncio.sleep(0.5)

            reader_task = asyncio.create_task(reader())
            publisher_task = asyncio.create_task(publisher())
            try:
                done, pending = await asyncio.wait(
                    {reader_task, publisher_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    exc = task.exception()
                    if exc:
                        raise exc
                return outcome
            finally:
                for task in list(self._captures):
                    task.cancel()
                if self._captures:
                    await asyncio.gather(*self._captures, return_exceptions=True)

    def _schedule_capture(self, send, payload: dict) -> None:
        machine_id = str(payload.get("machine_id") or "")
        request_id = str(payload.get("request_id") or "")
        try:
            requested_at = float(payload.get("requested_at"))
        except (TypeError, ValueError):
            return
        if not machine_id or not request_id or not math.isfinite(requested_at) or requested_at <= 0:
            return
        if request_id in self._capture_ids or len(self._captures) >= 8:
            return
        self._capture_ids.add(request_id)
        baseline = self.fleet.peek_frame(machine_id)
        received = time.monotonic()
        since_wall = time.time()
        task = asyncio.create_task(self._finish_capture(
            send, machine_id, request_id, requested_at, received, since_wall, baseline,
        ))
        self._captures.add(task)
        task.add_done_callback(self._captures.discard)

    async def _finish_capture(self, send, machine_id, request_id, requested_at, received, since_wall, baseline) -> None:
        lock = self._capture_locks.setdefault(machine_id, asyncio.Lock())
        async with lock:
            result = await asyncio.to_thread(self.fleet.capture_final, machine_id, since_wall, baseline)
            if not result:
                return
            frame, accepted = result
            captured_at = requested_at + (accepted - received)
            try:
                await send("camera.final", {
                    "machine_id": machine_id,
                    "request_id": request_id,
                    "captured_at": captured_at,
                    "image_base64": base64.b64encode(frame).decode("ascii"),
                })
            except Exception:
                return

    def _owns(self, handy_device_id) -> bool:
        target = str(handy_device_id or "")
        return not target or not self.device_id or target == self.device_id

    async def _run_command(self, send, payload: dict) -> None:
        command_id = payload.get("command_id")
        machine_id = payload.get("machine_id")
        command = str(payload.get("command") or "")
        inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        try:
            if command == "ports.list":
                from .ports import list_host_ports
                message = json.dumps({"ports": list_host_ports()}, ensure_ascii=False)
            elif command == "energy.configure":
                devices = inner.get("devices") if isinstance(inner.get("devices"), list) else []
                matched = [
                    device for device in devices
                    if isinstance(device, dict) and self._owns(device.get("handy_device_id"))
                ]
                if matched or not devices:
                    self.energy.configure(matched)
                message = f"{len(matched)} nobreak(s) em leitura."
            elif command == "energy.command":
                if not self._owns(inner.get("handy_device_id")):
                    message = "Comando de outro computador."
                else:
                    message = await asyncio.to_thread(
                        self.energy.command,
                        str(inner.get("sync_code") or ""),
                        str(inner.get("action") or ""),
                    )
            elif command == "app.update":
                from .updater import apply_update

                self.on_status(f"Atualizando para v{str(inner.get('version') or '').lstrip('v')}…")
                message = await asyncio.to_thread(apply_update, str(inner.get("version") or ""))
                self.on_status(message)
            elif command == "alexa.speak":
                announce = inner.get("announcement")
                result = await alexa.speak_async(
                    str(inner.get("serial") or ""),
                    str(inner.get("text") or "Teste do AditivaFlow."),
                    True if announce is None else bool(announce),
                )
                if not result.get("ok"):
                    raise RuntimeError(str(result.get("error") or "A Alexa não falou."))
                message = str(result.get("message") or "Fala enviada.")
            else:
                message = self.fleet.execute(machine_id, command, inner)
            await send("command.result", {
                "command_id": command_id,
                "success": True,
                "message": message,
            })
        except Exception as exc:
            await send("command.result", {
                "command_id": command_id,
                "success": False,
                "message": str(exc),
            })


def _alexa_status() -> dict:
    status = alexa.public_status()
    devices = []
    for row in status.get("devices") or []:
        if not isinstance(row, dict) or not row.get("serial"):
            continue
        devices.append({
            "serial": row.get("serial"),
            "name": row.get("name") or row.get("serial"),
            "online": bool(row.get("online")),
        })
    return {
        "linked": bool(status.get("linked")),
        "account": status.get("email") or "",
        "devices": devices,
    }


def _health() -> dict:
    from .ports import list_host_ports

    alexa_status = _alexa_status()
    payload = {
        "version": APP_VERSION,
        "app_version": APP_VERSION,
        "alexa_linked": alexa_status["linked"],
        "alexa_account": alexa_status["account"],
        "alexa_devices": alexa_status["devices"],
        "ports": list_host_ports(),
    }
    try:
        payload["cpu"] = psutil.cpu_percent(interval=None)
        memory = psutil.virtual_memory()
        payload["ram"] = int(memory.used / (1024 * 1024))
        payload["ram_percent"] = memory.percent
    except Exception:
        pass
    return payload
