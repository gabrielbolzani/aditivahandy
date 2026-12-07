"""Liga o snapshot da plataforma aos drivers do Hub, sem cadastro local."""

import base64
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from hashlib import sha1

from .cameras import CameraHub
from .config import HUB_DIR
from .protocol import map_state

if str(HUB_DIR) not in sys.path:
    sys.path.insert(0, str(HUB_DIR))

from printer_drivers import create_printer_from_config  # noqa: E402

SUPPORTED = {
    "bambulab": "bambu",
    "moonraker": "moonraker",
    "elegoo": "elegoo",
}


EXTERNAL_CAMERA_PROTOCOLS = {"esp32_remotecam"}


def _camera_host(value: str) -> str:
    host = str(value or "").strip()
    for prefix in ("http://", "https://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    host = host.rstrip("/")
    if not host or any(mark in host for mark in ("/", "\\", " ", "@")):
        return ""
    return host


def _external_camera_host(info: dict) -> str:
    protocol = str(info.get("external_camera_protocol") or "esp32_remotecam").lower()
    if protocol not in EXTERNAL_CAMERA_PROTOCOLS:
        return ""
    return _camera_host(str(info.get("external_camera_ip") or ""))


_JPEG_BUDGET = 1_000_000
_JPEG_SOF = {
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
}


def _jpeg_ok(data) -> bool:
    if not isinstance(data, (bytes, bytearray)) or len(data) < 100:
        return False
    return data.startswith(b"\xff\xd8") and data.rfind(b"\xff\xd9") > 20


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return None
    index = 2
    limit = len(data)
    while index + 3 < limit:
        if data[index] != 0xFF:
            index += 1
            continue
        while index < limit and data[index] == 0xFF:
            index += 1
        if index >= limit:
            return None
        marker = data[index]
        index += 1
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xD9 or index + 2 > limit:
            return None
        length = int.from_bytes(data[index:index + 2], "big")
        if length < 2 or index + length > limit:
            return None
        if marker in _JPEG_SOF and length >= 7:
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            if width > 0 and height > 0:
                return width, height
        if marker == 0xDA:
            return None
        index += length
    return None


def _transcode_jpeg(data: bytes, width: int, quality: int) -> bytes | None:
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0", "-an", "-vf", f"scale={width}:-2",
                "-q:v", str(quality), "-frames:v", "1", "-f", "mjpeg", "pipe:1",
            ],
            input=data,
            capture_output=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not _jpeg_ok(proc.stdout):
        return None
    return proc.stdout


def _fit_jpeg(data: bytes) -> bytes | None:
    """Deixa o JPEG em até 960 px de largura e cerca de 1 MB."""
    raw = bytes(data)
    if not _jpeg_ok(raw):
        return None
    size = _jpeg_size(raw)
    width = size[0] if size else 0
    if len(raw) <= _JPEG_BUDGET and 0 < width <= 960:
        return raw
    if shutil.which("ffmpeg") is None:
        return raw if len(raw) <= _JPEG_BUDGET else None
    target = min(width, 960) if width else 960
    for quality in (8, 16, 24, 31):
        fitted = _transcode_jpeg(raw, target, quality)
        if not fitted or len(fitted) > _JPEG_BUDGET:
            continue
        fitted_size = _jpeg_size(fitted)
        if fitted_size is None or fitted_size[0] <= 960:
            return fitted
    if target > 640:
        fitted = _transcode_jpeg(raw, 640, 24)
        if fitted and len(fitted) <= _JPEG_BUDGET:
            return fitted
    return raw if len(raw) <= _JPEG_BUDGET else None


def _png_ok(payload: str) -> bool:
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception:
        return False
    return len(raw) > 32 and raw.startswith(b"\x89PNG\r\n\x1a\n")


def _fetch_external_jpeg(host: str):
    # ESP32-RemoteCam: /raw é a foto rápida na resolução atual; /snapshot troca para UXGA e demora mais.
    for path in ("/raw", "/snapshot"):
        try:
            request = urllib.request.Request(
                f"http://{host}{path}",
                headers={"User-Agent": "AditivaHandy"},
            )
            with urllib.request.urlopen(request, timeout=4) as response:
                data = response.read(1_500_000)
            if _jpeg_ok(data):
                return bytes(data)
        except Exception:
            continue
    return None

TELEMETRY_KEYS = (
    "progress",
    "filename",
    "task_name",
    "layer",
    "total_layers",
    "remaining_time",
    "print_duration",
    "elapsed_time",
    "started_at",
    "temp_nozzle",
    "target_nozzle",
    "temp_nozzle_left",
    "temp_nozzle_right",
    "target_nozzle_left",
    "target_nozzle_right",
    "active_nozzle",
    "nozzle_count",
    "nozzle_diameter",
    "nozzle_diameter_left",
    "nozzle_diameter_right",
    "nozzle_type",
    "nozzle_type_left",
    "nozzle_type_right",
    "bed_type",
    "temp_bed",
    "target_bed",
    "chamber_temp",
    "target_chamber",
    "fan_part",
    "fan_aux",
    "fan_chamber",
    "speed_level",
    "led_val",
    "fan_val",
    "wifi_signal",
    "printer_type",
    "print_weight",
    "active_tray_name",
    "active_tray_uuid",
    "ams",
    "hms",
    "print_error",
    "serial",
    "ip",
    "last_update",
)


def _number(value):
    if value is None or value == "" or value == "--":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fingerprint(printer: dict) -> tuple:
    return (
        str(printer.get("protocol") or "").lower(),
        printer.get("ip") or "",
        printer.get("port"),
        printer.get("access_code") or "",
        printer.get("api_key") or "",
        printer.get("serial_number") or "",
    )


def _hub_config(printer: dict) -> dict:
    protocol = str(printer.get("protocol") or "").lower()
    ip = str(printer.get("ip") or "").strip()
    port = printer.get("port")
    if protocol == "moonraker" and port:
        try:
            port_number = int(port)
        except (TypeError, ValueError):
            port_number = 0
        if port_number and port_number not in (80, 443) and ":" not in ip:
            ip = f"{ip}:{port_number}"
    return {
        "id": printer.get("machine_id"),
        "name": printer.get("name") or "Máquina",
        "type": SUPPORTED[protocol],
        "ip": ip,
        "port": port,
        "serial": printer.get("serial_number") or "",
        "access_code": printer.get("access_code") or "",
        "total_usage": 0,
        "enabled": True,
    }


class PrinterFleet:
    def __init__(self):
        self._lock = threading.Lock()
        self._slots: dict[str, dict] = {}
        self._watched: set[str] = set()
        self._stop = threading.Event()
        self.cameras = CameraHub(self._start_camera, self._stop_camera)
        self._thread = threading.Thread(target=self._poll, name="handy-printers", daemon=True)
        self._thread.start()
        self._camera_thread = threading.Thread(
            target=self._watch_external_cameras, name="handy-external-cameras", daemon=True,
        )
        self._camera_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.cameras.close()
        with self._lock:
            slots = list(self._slots.values())
            self._slots.clear()
        for slot in slots:
            self._stop_driver(slot.get("driver"))

    def apply_snapshot(self, printers: list) -> None:
        incoming = {}
        for item in printers or []:
            machine_id = str(item.get("machine_id") or "")
            if machine_id:
                incoming[machine_id] = item

        with self._lock:
            gone = [machine_id for machine_id in self._slots if machine_id not in incoming]
            replaced = []
            for machine_id in gone:
                self._stop_driver(self._slots.pop(machine_id).get("driver"))

            for machine_id, item in incoming.items():
                protocol = str(item.get("protocol") or "").lower()
                current = self._slots.get(machine_id)
                finger = _fingerprint(item)
                if current and current["finger"] == finger:
                    current["info"] = item
                    continue
                replaced.append(machine_id)
                carry = 0.0
                if current:
                    carry = self._unsent_hours(current)
                    self._stop_driver(current.get("driver"))
                driver = None
                note = ""
                if protocol not in SUPPORTED:
                    note = "Protocolo ainda sem driver neste computador."
                elif not item.get("ip"):
                    note = "A plataforma não enviou o IP desta máquina."
                else:
                    try:
                        driver = create_printer_from_config(_hub_config(item))
                        if driver is None:
                            note = "Não foi possível abrir o driver."
                    except Exception as exc:
                        note = str(exc)
                        driver = None
                self._slots[machine_id] = {
                    "info": item,
                    "finger": finger,
                    "driver": driver,
                    "note": note,
                    "last_camera": 0.0,
                    "camera_hash": "",
                    "thumb_name": "",
                    "usage_sent": 0.0,
                    "usage_carry": carry,
                    "usage_pending": None,
                }
        for machine_id in gone:
            self.cameras.mark_stopped(machine_id)
        for machine_id in replaced:
            self.cameras.mark_stopped(machine_id)
        self.cameras.sync()

    def watch_cameras(self, machines: list) -> None:
        wanted = {str(item) for item in machines if str(item)}
        with self._lock:
            added = wanted - self._watched
            self._watched = wanted
            for machine_id in added:
                slot = self._slots.get(machine_id)
                if slot is not None:
                    slot["camera_hash"] = ""
        self.cameras.replace_platform(wanted)

    def _start_camera(self, machine_id: str) -> bool:
        with self._lock:
            slot = self._slots.get(machine_id)
            if slot is None:
                return False
            host = _external_camera_host(slot.get("info") or {})
            driver = slot.get("driver")
            if host:
                slot["external_live"] = True
                return True
        if driver is not None and hasattr(driver, "start_camera"):
            driver.start_camera()
            return True
        return False

    def _stop_camera(self, machine_id: str) -> None:
        with self._lock:
            slot = self._slots.get(machine_id)
            driver = slot.get("driver") if slot else None
            if slot is not None:
                slot["external_live"] = False
        if driver is not None and hasattr(driver, "stop_camera"):
            driver.stop_camera()

    def peek_frame(self, machine_id: str):
        with self._lock:
            slot = self._slots.get(machine_id)
            if slot is None:
                return None
            if _external_camera_host(slot.get("info") or {}):
                return slot.get("external_frame")
            driver = slot.get("driver")
            return getattr(driver, "last_frame", None) if driver is not None else None

    def capture_final(self, machine_id: str, since_wall: float, baseline):
        """Espera um JPEG capturado depois do pedido e diferente do quadro anterior.

        Devolve (jpeg, instante monotônico da captura) ou None.
        """
        token = f"capture:{time.monotonic_ns()}"
        self.cameras.acquire(machine_id, token)
        try:
            remaining = since_wall + 15 - time.time()
            if remaining <= 0:
                return None
            deadline = time.monotonic() + remaining
            baseline_hash = sha1(baseline).hexdigest() if _jpeg_ok(baseline) else None
            rejected: set[str] = set()
            while time.monotonic() < deadline and not self._stop.is_set():
                frame = self._candidate_frame(machine_id, since_wall)
                if _jpeg_ok(frame):
                    digest = sha1(frame).hexdigest()
                    if digest != baseline_hash and digest not in rejected:
                        accepted = time.monotonic()
                        fitted = _fit_jpeg(bytes(frame))
                        if fitted:
                            return fitted, accepted
                        rejected.add(digest)
                pause = deadline - time.monotonic()
                if pause <= 0 or self._stop.wait(min(0.25, pause)):
                    break
            return None
        finally:
            self.cameras.release(machine_id, token)

    def _candidate_frame(self, machine_id: str, since_wall: float):
        with self._lock:
            slot = self._slots.get(machine_id)
            if slot is None:
                return None
            info = slot.get("info") or {}
            driver = slot.get("driver")
            cached = slot.get("external_frame")
        host = _external_camera_host(info)
        if host:
            fresh = _fetch_external_jpeg(host)
            if fresh is None:
                return None
            if fresh != cached:
                with self._lock:
                    current = self._slots.get(machine_id)
                    if current is not None:
                        current["external_frame_at"] = time.time()
                        current["external_frame"] = fresh
            return fresh
        if driver is None:
            return None
        frame = getattr(driver, "last_frame", None)
        captured = float(getattr(driver, "last_frame_at", 0) or 0)
        if _jpeg_ok(frame) and captured > since_wall:
            return frame
        return None

    def rows(self) -> list[dict]:
        with self._lock:
            rows = []
            for machine_id, slot in self._slots.items():
                info = slot["info"]
                status = {}
                if slot["driver"] is not None:
                    try:
                        status = slot["driver"].get_status() or {}
                    except Exception:
                        status = {}
                rows.append({
                    "machine_id": machine_id,
                    "name": info.get("name") or "Máquina",
                    "protocol": info.get("protocol") or "",
                    "ip": info.get("ip") or "",
                    "state": map_state(status.get("state")) if slot["driver"] else "offline",
                    "progress": status.get("progress") or 0,
                    "note": slot["note"],
                })
            return rows

    def snapshot_states(self) -> dict[str, str]:
        states = {}
        with self._lock:
            slots = list(self._slots.items())
        for machine_id, slot in slots:
            driver = slot.get("driver")
            if driver is None:
                states[machine_id] = "offline"
                continue
            try:
                status = driver.get_status() or {}
            except Exception:
                states[machine_id] = "offline"
                continue
            states[machine_id] = map_state(status.get("state"))
        return states

    def collect_telemetry(self) -> list[dict]:
        items = []
        with self._lock:
            slots = list(self._slots.items())
        for machine_id, slot in slots:
            driver = slot.get("driver")
            if driver is None:
                continue
            try:
                status = driver.get_status() or {}
            except Exception:
                continue
            payload = {"machine_id": machine_id, "state": map_state(status.get("state"))}
            for key in TELEMETRY_KEYS:
                if key not in status:
                    continue
                value = status.get(key)
                if value is None or value == "":
                    continue
                if key in ("filename", "task_name", "active_tray_name", "active_tray_uuid", "serial", "ip", "printer_type", "nozzle_type", "nozzle_type_left", "nozzle_type_right", "bed_type", "started_at"):
                    payload[key] = value
                elif key in ("ams", "hms", "print_error"):
                    payload[key] = value
                else:
                    number = _number(value)
                    if number is not None:
                        payload[key] = number
            if str(slot["info"].get("protocol") or "").lower() == "elegoo" and "remaining_time" in payload:
                payload["remaining_time"] = int(payload["remaining_time"] * 60)
            payload["last_update"] = time.time()
            firmware = status.get("firmware_update") or {}
            if isinstance(firmware, dict):
                if firmware.get("current"):
                    payload["firmware_version"] = firmware["current"]
                if firmware.get("latest"):
                    payload["firmware_version_latest"] = firmware["latest"]
            counted = _number(status.get("total_usage")) or 0.0
            delta = max(0.0, counted - float(slot.get("usage_sent") or 0)) + float(slot.get("usage_carry") or 0)
            if delta >= 1 / 3600:
                payload["usage_delta_hours"] = round(delta, 6)
                slot["usage_pending"] = counted
            items.append(payload)
        return items

    def commit_usage(self) -> None:
        with self._lock:
            for slot in self._slots.values():
                pending = slot.get("usage_pending")
                if pending is None:
                    continue
                slot["usage_sent"] = pending
                slot["usage_carry"] = 0.0
                slot["usage_pending"] = None

    @staticmethod
    def _unsent_hours(slot: dict) -> float:
        driver = slot.get("driver")
        counted = 0.0
        if driver is not None:
            try:
                counted = _number((driver.get_status() or {}).get("total_usage")) or 0.0
            except Exception:
                counted = 0.0
        return max(0.0, counted - float(slot.get("usage_sent") or 0)) + float(slot.get("usage_carry") or 0)

    def collect_media(self) -> list[tuple[str, dict]]:
        messages = []
        now = time.time()
        with self._lock:
            watched = set(self._watched)
            slots = list(self._slots.items())
        for machine_id, slot in slots:
            driver = slot.get("driver")
            external_ip = _external_camera_host(slot.get("info") or {})
            if external_ip:
                frame = slot.get("external_frame")
                if not _jpeg_ok(frame):
                    frame = None
            else:
                if driver is None:
                    continue
                frame = getattr(driver, "last_frame", None)
                if not _jpeg_ok(frame):
                    frame = None
            if machine_id in watched and frame is not None and now - slot["last_camera"] >= 8:
                digest = sha1(frame).hexdigest()
                if digest != slot["camera_hash"]:
                    fitted = _fit_jpeg(bytes(frame))
                    with self._lock:
                        current = self._slots.get(machine_id)
                        still = current is slot and machine_id in self._watched and digest != slot["camera_hash"]
                        if still:
                            slot["last_camera"] = now
                            if fitted:
                                slot["camera_hash"] = digest
                    if still and fitted:
                        messages.append((
                            "camera.frame",
                            {
                                "machine_id": machine_id,
                                "image_base64": base64.b64encode(fitted).decode("ascii"),
                            },
                        ))
            cover = None
            filename = ""
            status = {}
            try:
                status = driver.get_status() or {}
                cover = status.get("cover_image")
                filename = str(status.get("filename") or status.get("task_name") or "")
            except Exception:
                cover = None
            plate = str(status.get("plate_idx") or status.get("gcode_file") or "")
            cover_plate = str(status.get("_cover_plate") or "")
            plate_marks = [item for item in (str(status.get("plate_idx") or ""), str(status.get("gcode_file") or "")) if item]
            if cover_plate and plate_marks and not any(
                cover_plate == item or f"plate_{cover_plate}.gcode" in item
                for item in plate_marks
            ):
                cover = None
            if isinstance(cover, str) and not _png_ok(cover):
                cover = None
            thumb_token = f"{filename}|{plate}"
            if isinstance(cover, str) and cover and not cover.startswith("http") and filename and thumb_token != slot["thumb_name"]:
                slot["thumb_name"] = thumb_token
                messages.append((
                    "printer.thumbnail",
                    {
                        "machine_id": machine_id,
                        "filename": filename or "job",
                        "image_base64": cover,
                    },
                ))
        return messages

    def execute(self, machine_id: str, command: str, payload: dict | None) -> str:
        with self._lock:
            slot = self._slots.get(str(machine_id))
            driver = slot.get("driver") if slot else None
        if driver is None:
            raise RuntimeError("Esta máquina não está conectada neste computador.")
        payload = payload if isinstance(payload, dict) else {}
        name = {
            "set_led": "led",
            "set_speed": "speed",
            "set_fan": "fan",
        }.get(command, command)
        kwargs = {}
        if "val" in payload:
            kwargs["val"] = payload["val"]
        elif "value" in payload:
            kwargs["val"] = payload["value"]
        if "gcode" in payload:
            kwargs["gcode"] = payload["gcode"]
        driver.send_command(name, **kwargs)
        return "comando enviado"

    def _watch_external_cameras(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                targets = [
                    (machine_id, _external_camera_host(slot.get("info") or {}))
                    for machine_id, slot in self._slots.items()
                    if slot.get("external_live")
                ]
            for machine_id, host in targets:
                frame = _fetch_external_jpeg(host) if host else None
                with self._lock:
                    slot = self._slots.get(machine_id)
                    if slot is None:
                        continue
                    if slot.get("external_ip") != host:
                        slot["external_ip"] = host
                        slot["external_frame"] = None
                        slot["external_frame_at"] = 0.0
                        slot["camera_hash"] = ""
                    if frame is not None:
                        if frame != slot.get("external_frame"):
                            slot["external_frame_at"] = time.time()
                        slot["external_frame"] = frame
            if self._stop.wait(8):
                return

    def _poll(self) -> None:
        while not self._stop.wait(1):
            with self._lock:
                drivers = [slot.get("driver") for slot in self._slots.values()]
            for driver in drivers:
                if driver is None:
                    continue
                try:
                    driver.update()
                except Exception:
                    pass

    @staticmethod
    def _stop_driver(driver) -> None:
        if driver is None:
            return
        try:
            driver.stop()
        except Exception:
            pass
