#!/usr/bin/env python3
"""
Lab Environment Monitor
=======================
Logs temperature and humidity from the devices cabled to this computer and
shows them on screen: the current readings for every measurement point and a
chart of the last 24 or 48 hours, with the target band when one is set.

The same program runs on every lab PC. What differs is the settings file,
"lab_monitor_config.json", which sits beside the program and lists the
devices cabled to that PC. It is created with a starter entry on first run.

Usage:
    python lab_monitor.py              window + logging
    python lab_monitor.py --demo       preview with simulated data, no devices
    python lab_monitor.py --headless   logging only, no window

Keys in the window:  F11 full screen,  Esc leave full screen.

Data files: one CSV per PC per day in the "data" folder, written locally
first. If "sync_dir" is set in the settings (for example a OneDrive folder),
the day's file is copied there every few minutes.

Requirements: Python 3.8+ and matplotlib (the same as the Crush Reader).
Lab PCs get it as a single .exe built by the repository's GitHub workflow.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

__version__ = "0.6.0"

CONFIG_NAME = "lab_monitor_config.json"
CSV_HEADER = ["timestamp_utc", "timestamp_local", "location", "device",
              "sensor", "quantity", "value", "unit"]
UNITS = {"temperature": "degC", "relative_humidity": "%RH", "dew_point": "degC",
         "temperature_setpoint": "degC", "relative_humidity_setpoint": "%RH"}
DEFAULT_SENSOR = {"ithx": "probe1", "demo": "probe1", "quattro": "chamber", "f4t": "chamber",
                  "vaisala": "probe"}
KEEP_HOURS = 49                       # history held in memory
STALE_MIN_SECONDS = 120               # "no data" after this, or 3 intervals

DEFAULT_CONFIG = {
    "title": "Lab Environment Monitor",
    "data_dir": "data",
    "sync_dir": "",
    "sync_minutes": 5,
    "default_hours": 24,
    "fullscreen": False,
    "points": [
        {
            "name": "Corrugated Lab room",
            "device": "Omega iTHX-SD",
            "driver": "ithx",
            "host": "192.168.1.200",
            "port": 2000,
            "sensor": "probe1",
            "interval_s": 30,
            "targets": {}
        }
    ]
}

DEMO_CONFIG = {
    "title": "Lab Environment Monitor",
    "data_dir": "",
    "sync_dir": "",
    "sync_minutes": 5,
    "default_hours": 24,
    "fullscreen": False,
    "points": [
        {"name": "Conditioning room", "device": "Simulated", "driver": "demo",
         "sensor": "probe1", "interval_s": 5,
         "demo": {"temperature": 23.0, "relative_humidity": 50.0},
         "targets": {"temperature": {"target": 23.0, "tolerance": 1.0},
                     "relative_humidity": {"target": 50.0, "tolerance": 2.0}}},
        {"name": "Walk-in fridge", "device": "Simulated", "driver": "demo",
         "sensor": "probe1", "interval_s": 5,
         "demo": {"temperature": 5.0, "relative_humidity": 70.0},
         "targets": {"temperature": {"target": 5.0, "tolerance": 2.0}}},
    ]
}


# ---------------------------------------------------------------------------
#  Drivers: one function per kind of device.
#  Each returns a list of (sensor, quantity, value) tuples.
# ---------------------------------------------------------------------------

SRAC_PATTERN = re.compile(r"([THD])([12])\s*([+-]?\d+(?:\.\d+)?)")
NUMBER_PATTERN = re.compile(r"[+-]?\d+(?:\.\d+)?")
ITHX_LETTERS = {"T": "temperature", "H": "relative_humidity", "D": "dew_point"}


def _tcp_command(host: str, port: int, command: str, timeout: float = 4.0) -> str:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((command + "\r").encode("ascii"))
        chunks = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data = sock.recv(256)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
            if b"".join(chunks).endswith((b"\r", b"\n", b";")):
                break
            sock.settimeout(0.5)
        return b"".join(chunks).decode("ascii", errors="replace")


def read_ithx(point: dict) -> list[tuple[str, str, float]]:
    """Omega iTHX-SD over Ethernet, text commands on TCP port 2000."""
    host = point.get("host", "192.168.1.200")
    port = int(point.get("port", 2000))
    reply = _tcp_command(host, port, "*SRAC")
    readings = [(f"probe{probe}", ITHX_LETTERS[letter], float(number))
                for letter, probe, number in SRAC_PATTERN.findall(reply)]
    if not readings:
        for letter, command in (("T", "*SRTC"), ("H", "*SRH"), ("D", "*SRDC")):
            match = NUMBER_PATTERN.search(_tcp_command(host, port, command))
            if match:
                readings.append(("probe1", ITHX_LETTERS[letter], float(match.group())))
    if not readings:
        raise OSError(f"no usable reply from {host}:{port}")
    return readings


QUATTRO_QUERIES = (("temperature", "? C1"), ("relative_humidity", "? C2"),
                   ("temperature_setpoint", "? SP1"), ("relative_humidity_setpoint", "? SP2"))


def read_quattro(point: dict) -> list[tuple[str, str, float]]:
    """Tenney chamber with a Synergy Quattro controller, command port 5000.

    Sends query commands only ("? ..."), which ask for a value. It never
    sends a set command, so it cannot change the chamber.
    """
    host = point["host"]
    port = int(point.get("port", 5000))
    sensor = point_sensor(point)
    readings = []
    with socket.create_connection((host, port), timeout=4.0) as sock:
        for quantity, command in QUATTRO_QUERIES:
            if not command.startswith("?"):
                raise ValueError("only query commands are allowed")
            sock.settimeout(3.0)
            sock.sendall((command + "\r\n").encode("ascii"))
            chunks = []
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    data = sock.recv(256)
                except socket.timeout:
                    break
                if not data:
                    break
                chunks.append(data)
                if b"".join(chunks).endswith((b"\r", b"\n")):
                    break
            match = NUMBER_PATTERN.search(b"".join(chunks).decode("ascii", errors="replace"))
            if match:                    # a channel that is off answers without a number
                readings.append((sensor, quantity, float(match.group())))
    if not any(q == "temperature" for _s, q, _v in readings):
        raise OSError(f"no usable reply from {host}:{port}")
    return readings


F4T_QUERIES = (("temperature", ":SOURCE:CLOOP1:PVALUE?"),
               ("temperature_setpoint", ":SOURCE:CLOOP1:SPOINT?"),
               ("relative_humidity", ":SOURCE:CLOOP2:PVALUE?"),
               ("relative_humidity_setpoint", ":SOURCE:CLOOP2:SPOINT?"))


def _ask(sock: socket.socket, command: str, timeout: float = 3.0) -> str:
    """Send one query (must end in "?") with CR+LF and return the reply line."""
    if not command.endswith("?"):
        raise ValueError("only query commands are allowed")
    sock.settimeout(timeout)
    sock.sendall((command + "\r\n").encode("ascii"))
    chunks = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = sock.recv(256)
        except socket.timeout:
            break
        if not data:
            break
        chunks.append(data)
        if b"".join(chunks).endswith((b"\r", b"\n")):
            break
    return b"".join(chunks).decode("ascii", errors="replace").strip()


def read_f4t(point: dict) -> list[tuple[str, str, float]]:
    """Tenney chamber with a Watlow F4T controller, text commands on port 5025.

    Control loop 1 is temperature and loop 2 is humidity on this chamber.
    Sends query commands only (ending in "?"), so it cannot change the
    chamber. If the controller reports in Fahrenheit, values are converted;
    the controller's own unit setting is never touched.
    """
    host = point["host"]
    port = int(point.get("port", 5025))
    sensor = point_sensor(point)
    readings = []
    with socket.create_connection((host, port), timeout=4.0) as sock:
        fahrenheit = _ask(sock, ":UNIT:TEMPERATURE?").upper().startswith("F")
        for quantity, command in F4T_QUERIES:
            match = NUMBER_PATTERN.search(_ask(sock, command))
            if not match:
                continue
            value = float(match.group())
            if fahrenheit and quantity.startswith("temperature"):
                value = (value - 32.0) * 5.0 / 9.0
            readings.append((sensor, quantity, value))
    if not any(q == "temperature" for _s, q, _v in readings):
        raise OSError(f"no usable reply from {host}:{port}")
    return readings


# --- Vaisala Indigo probes (TMP1, HMP...) on the Vaisala USB adapter -----------
VAISALA_USB = (0x1843, 0x0200)        # the adapter: a Silicon Labs CP210x chip
VAISALA_REGISTERS = {"relative_humidity": 0x0000, "temperature": 0x0002}
_VAISALA_LOCK = threading.Lock()


def _crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


class _UsbAdapter:
    """The adapter driven directly over USB (needed on a Mac, which has no
    driver for it). Standard CP210x requests: enable, speed, 8-N-2, lines.
    DTR on and RTS off is the setting the adapter answered with."""

    def __init__(self, dev, baud: int):
        self.dev = dev
        intf = dev.get_active_configuration()[(0, 0)]
        self.intf = intf.bInterfaceNumber
        self.ep_in = self.ep_out = None
        for ep in intf:
            if ep.bmAttributes & 0x03 == 0x02:
                if ep.bEndpointAddress & 0x80:
                    self.ep_in = ep.bEndpointAddress
                else:
                    self.ep_out = ep.bEndpointAddress
        if self.ep_in is None or self.ep_out is None:
            raise OSError("unexpected USB adapter")
        self._ctrl(0x00, 1)                                   # enable
        self._ctrl(0x1E, 0, struct.pack("<I", baud))          # speed
        self._ctrl(0x03, 0x0802)                              # 8 data, no parity, 2 stop
        self._ctrl(0x13, 0, struct.pack("<IIII", 1, 0, 128, 128))   # no flow control
        self._ctrl(0x07, 0x0301)                              # DTR on, RTS off
        self._ctrl(0x12, 0x000F)                              # empty the buffers

    def _ctrl(self, request: int, value: int, data: Optional[bytes] = None) -> None:
        self.dev.ctrl_transfer(0x41, request, value, self.intf, data, 1000)

    def write(self, data: bytes) -> None:
        self.dev.write(self.ep_out, data, 1000)

    def read_some(self) -> bytes:
        try:
            return bytes(self.dev.read(self.ep_in, 64, 30))
        except Exception as exc:
            text = (type(exc).__name__ + " " + str(exc)).lower()
            if "timeout" in text or "timed out" in text:
                return b""
            raise

    def close(self) -> None:
        try:
            self._ctrl(0x00, 0)
        except Exception:
            pass
        try:
            import usb.util  # type: ignore
            usb.util.dispose_resources(self.dev)
        except Exception:
            pass


class _ComPort:
    """The adapter as an ordinary serial port (Windows, with Vaisala's driver)."""

    def __init__(self, name: str, baud: int):
        try:
            import serial  # type: ignore
        except ImportError:
            raise RuntimeError("needs the pyserial Python package") from None
        self.ser = serial.Serial()
        self.ser.port, self.ser.baudrate, self.ser.timeout = name, baud, 0.03
        self.ser.bytesize, self.ser.parity, self.ser.stopbits = 8, "N", 2
        self.ser.dtr, self.ser.rts = True, False
        self.ser.open()
        self.ser.reset_input_buffer()

    def write(self, data: bytes) -> None:
        self.ser.write(data)
        self.ser.flush()

    def read_some(self) -> bytes:
        return self.ser.read(64)

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass


def _find_vaisala_usb():
    try:
        import usb.core  # type: ignore
    except ImportError:
        raise RuntimeError("needs the pyusb and libusb-package Python packages") from None
    try:
        import libusb_package  # type: ignore
        return libusb_package.find(idVendor=VAISALA_USB[0], idProduct=VAISALA_USB[1])
    except ImportError:
        return usb.core.find(idVendor=VAISALA_USB[0], idProduct=VAISALA_USB[1])


def _modbus_read_float(link, address: int, register: int, timeout: float = 1.0) -> float:
    """Modbus RTU function 03 (read only). Vaisala sends the low word first."""
    frame = struct.pack(">BBHH", address, 0x03, register, 2)
    frame += _crc16(frame)
    link.write(frame)
    reply = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(reply) < 9 + (len(frame) if reply.startswith(frame) else 0):
        reply += link.read_some()
    if reply.startswith(frame):                 # some adapters echo the request
        reply = reply[len(frame):]
    if len(reply) < 9 or _crc16(reply[:7]) != reply[7:9] or reply[:3] != bytes([address, 3, 4]):
        raise OSError("no valid reply from the probe")
    low, high = struct.unpack(">HH", reply[3:7])
    return struct.unpack(">f", struct.pack(">HH", high, low))[0]


def read_vaisala(point: dict) -> list[tuple[str, str, float]]:
    """Vaisala Indigo-family probe on the Vaisala USB adapter. Reads only.

    "serial_port": "usb" talks to the adapter directly (Mac); a name such as
    "COM5" uses the serial port Vaisala's Windows driver creates.
    A TMP1 gives temperature; a humidity probe of the same family gives both.
    """
    address = int(point.get("address", 240))
    baud = int(point.get("baud", 19200))
    port = str(point.get("serial_port", "usb"))
    sensor = point_sensor(point)
    readings = []
    with _VAISALA_LOCK:
        if port.lower() == "usb":
            dev = _find_vaisala_usb()
            if dev is None:
                raise OSError("Vaisala USB adapter not found")
            link = _UsbAdapter(dev, baud)
        else:
            link = _ComPort(port, baud)
        try:
            for quantity in point.get("quantities", ["temperature"]):
                try:
                    value = _modbus_read_float(link, address, VAISALA_REGISTERS[quantity])
                except OSError:                 # one retry: the first request after
                    time.sleep(0.2)             # opening is occasionally missed
                    value = _modbus_read_float(link, address, VAISALA_REGISTERS[quantity])
                if not math.isnan(value):
                    readings.append((sensor, quantity, value))
        finally:
            link.close()
    if not readings:
        raise OSError("probe reports no value")
    return readings


def demo_value(base: float, swing: float, now: float, seed: float) -> float:
    slow = math.sin(now / 5400.0 + seed) * swing
    fast = math.sin(now / 600.0 + seed * 3.0) * swing * 0.25
    return base + slow + fast


def read_demo(point: dict) -> list[tuple[str, str, float]]:
    """Simulated values for previewing the window without any device."""
    now = time.time()
    base = point.get("demo", {})
    seed = (sum(map(ord, point.get("name", ""))) % 17) / 3.0
    temp = demo_value(base.get("temperature", 23.0), 0.6, now, seed) + random.uniform(-0.05, 0.05)
    out = [("probe1", "temperature", round(temp, 1))]
    if "relative_humidity" in base:
        rh = demo_value(base["relative_humidity"], 1.6, now, seed + 1.0) + random.uniform(-0.2, 0.2)
        out.append(("probe1", "relative_humidity", round(rh, 1)))
    return out


DRIVERS = {"ithx": read_ithx, "demo": read_demo, "quattro": read_quattro, "f4t": read_f4t,
           "vaisala": read_vaisala}


# ---------------------------------------------------------------------------
#  Settings
# ---------------------------------------------------------------------------

def app_dir() -> Path:
    if getattr(sys, "frozen", False):            # packaged .exe
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def load_config(path: Path) -> dict:
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    config = json.loads(path.read_text(encoding="utf-8"))
    merged = dict(DEFAULT_CONFIG)
    merged.update(config)
    return merged


def point_decimals(point: dict) -> int:
    """How many decimals to log and show (a reference probe wants 2)."""
    return max(0, min(3, int(point.get("decimals", 1))))


def point_sensor(point: dict) -> str:
    return point.get("sensor") or DEFAULT_SENSOR.get(point.get("driver", ""), "probe1")


def pc_name() -> str:
    name = socket.gethostname().split(".")[0]
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "pc"


# ---------------------------------------------------------------------------
#  Storage: CSV files on disk, recent history in memory
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.series: dict[tuple[str, str], tuple[list[float], list[float]]] = {}

    def csv_path(self, when_utc: datetime) -> Path:
        return self.data_dir / f"{pc_name()}_{when_utc:%Y-%m-%d}.csv"

    def _remember(self, point: str, quantity: str, epoch: float, value: float) -> None:
        times, values = self.series.setdefault((point, quantity), ([], []))
        if times and epoch <= times[-1]:
            return
        times.append(epoch)
        values.append(value)
        cutoff = epoch - KEEP_HOURS * 3600
        if times[0] < cutoff - 3600:
            keep = bisect_left(times, cutoff)
            del times[:keep]
            del values[:keep]

    def record(self, point: dict, readings: list[tuple[str, str, float]]) -> None:
        now_utc = datetime.now(timezone.utc)
        epoch = now_utc.timestamp()
        path = self.csv_path(now_utc)
        with self.lock:
            is_new = not path.exists()
            with path.open("a", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if is_new:
                    writer.writerow(CSV_HEADER)
                for sensor, quantity, value in readings:
                    writer.writerow([now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                     now_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                                     point["name"], point.get("device", ""),
                                     sensor, quantity, f"{value:.{point_decimals(point)}f}",
                                     UNITS.get(quantity, "")])
                    self._remember(point["name"], quantity, epoch, value)

    def load_history(self, points: list[dict]) -> None:
        """Read the last few days of this PC's files so the chart survives a restart."""
        wanted = {(p["name"], point_sensor(p)) for p in points}
        today = datetime.now(timezone.utc).date()
        rows = []
        for back in range(3, -1, -1):
            path = self.data_dir / f"{pc_name()}_{today - timedelta(days=back):%Y-%m-%d}.csv"
            if not path.exists():
                continue
            try:
                with path.open(newline="", encoding="utf-8") as handle:
                    for row in csv.DictReader(handle):
                        if (row.get("location"), row.get("sensor")) not in wanted:
                            continue
                        try:
                            stamp = datetime.strptime(row["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ")
                            rows.append((calendar.timegm(stamp.timetuple()),
                                         row["location"], row["quantity"],
                                         float(row["value"])))
                        except (KeyError, ValueError):
                            continue
            except OSError:
                continue
        rows.sort()
        cutoff = time.time() - KEEP_HOURS * 3600
        with self.lock:
            for epoch, name, quantity, value in rows:
                if epoch >= cutoff:
                    self._remember(name, quantity, epoch, value)

    def preload_demo(self, points: list[dict]) -> None:
        now = time.time()
        with self.lock:
            for point in points:
                base = point.get("demo", {})
                seed = (sum(map(ord, point["name"])) % 17) / 3.0
                for step in range(48 * 60, 0, -1):
                    epoch = now - step * 60
                    self._remember(point["name"], "temperature", epoch,
                                   demo_value(base.get("temperature", 23.0), 0.6, epoch, seed))
                    if "relative_humidity" in base:
                        self._remember(point["name"], "relative_humidity", epoch,
                                       demo_value(base["relative_humidity"], 1.6, epoch, seed + 1.0))

    def get(self, point: str, quantity: str, since: float) -> tuple[list[float], list[float]]:
        with self.lock:
            times, values = self.series.get((point, quantity), ([], []))
            start = bisect_left(times, since)
            return times[start:], values[start:]

    def latest(self, point: str, quantity: str) -> Optional[tuple[float, float]]:
        with self.lock:
            times, values = self.series.get((point, quantity), ([], []))
            return (times[-1], values[-1]) if times else None


# ---------------------------------------------------------------------------
#  Background work: one reader per point, one copier for the sync folder
# ---------------------------------------------------------------------------

class Poller(threading.Thread):
    def __init__(self, point: dict, store: Store, events: "queue.Queue", stop: threading.Event):
        super().__init__(daemon=True)
        self.point, self.store, self.events, self.stop_event = point, store, events, stop
        self.last_error = ""

    def run(self) -> None:
        interval = max(2.0, float(self.point.get("interval_s", 30)))
        driver = DRIVERS.get(self.point.get("driver", ""))
        sensor = point_sensor(self.point)
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                if driver is None:
                    raise ValueError(f"unknown driver '{self.point.get('driver')}'")
                readings = [r for r in driver(self.point) if r[0] == sensor]
                if not readings:
                    raise OSError(f"device answered but has no '{sensor}'")
                self.store.record(self.point, readings)
                self.last_error = ""
                self.events.put(("reading", self.point["name"]))
            except Exception as exc:                      # keep logging no matter what
                if isinstance(exc, (OSError, socket.timeout)):
                    self.last_error = "cannot reach the device"
                else:
                    self.last_error = str(exc)
                self.events.put(("error", self.point["name"]))
            self.stop_event.wait(max(0.5, interval - (time.monotonic() - started)))


class Syncer(threading.Thread):
    """Copies the current day's file (and yesterday's) to the sync folder."""

    def __init__(self, store: Store, sync_dir: Path, minutes: float, stop: threading.Event):
        super().__init__(daemon=True)
        self.store, self.sync_dir, self.stop_event = store, sync_dir, stop
        self.period = max(60.0, minutes * 60.0)
        self.status = "Waiting for first copy"

    def copy_once(self) -> None:
        self.sync_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        copied = 0
        for when in (now - timedelta(days=1), now):
            source = self.store.csv_path(when)
            if not source.exists():
                continue
            with self.store.lock:
                temp_name = self.sync_dir / (source.name + ".part")
                shutil.copyfile(source, temp_name)
            os.replace(temp_name, self.sync_dir / source.name)
            copied += 1
        self.status = f"Copied to sync folder at {datetime.now():%H:%M}" if copied else "Nothing to copy yet"

    def run(self) -> None:
        self.stop_event.wait(20)
        while not self.stop_event.is_set():
            try:
                self.copy_once()
            except Exception as exc:
                self.status = f"Sync folder problem: {exc}"
            self.stop_event.wait(self.period)


# ---------------------------------------------------------------------------
#  Status of a point
# ---------------------------------------------------------------------------

def target_band(point: dict, store: "Store", quantity: str) -> Optional[tuple[float, Optional[float]]]:
    """Current (target, tolerance) for a quantity, or None when there is none.

    A fixed target comes from "targets" in the settings. A chamber reports its
    own setpoint, which is used as the target, with the tolerance taken from
    "tolerances" in the settings (no tolerance means no in-range check).
    """
    spec = (point.get("targets") or {}).get(quantity)
    if spec:
        return float(spec["target"]), float(spec["tolerance"])
    setpoint = store.latest(point["name"], quantity + "_setpoint")
    if setpoint is None:
        return None
    tolerance = (point.get("tolerances") or {}).get(quantity)
    return setpoint[1], (float(tolerance) if tolerance is not None else None)


def point_status(point: dict, store: Store, error: str) -> tuple[str, str, str]:
    """Returns (kind, icon, label). kind is good, warning, critical or idle.
    A point marked "optional" (a probe that is only plugged in sometimes)
    shows as idle rather than as a fault when it is not answering."""
    latest = store.latest(point["name"], "temperature")
    stale_after = max(STALE_MIN_SECONDS, 3 * float(point.get("interval_s", 30)))
    optional = bool(point.get("optional"))
    if latest is None:
        if optional:
            return ("idle", "○", "Not connected")
        return ("critical", "✕", f"No data yet{': ' + error if error else ''}")
    age = time.time() - latest[0]
    if age > stale_after and optional:
        return ("idle", "○", f"Not connected (last reading {datetime.fromtimestamp(latest[0]):%H:%M})")
    if age > stale_after:
        minutes = int(age // 60)
        waited = f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"
        return ("critical", "✕", f"No data for {waited}")
    outside = []
    checked = 0
    for quantity in ("temperature", "relative_humidity"):
        band = target_band(point, store, quantity)
        current = store.latest(point["name"], quantity)
        if band is None or band[1] is None or current is None:
            continue
        checked += 1
        if abs(current[1] - band[0]) > band[1]:
            outside.append("temperature" if quantity == "temperature" else "humidity")
    if outside:
        return ("warning", "▲", "Out of range: " + " and ".join(outside))
    if checked:
        return ("good", "✓", "In range")
    return ("good", "✓", "Reading")


# ---------------------------------------------------------------------------
#  Window
# ---------------------------------------------------------------------------

SURFACE = "#ffffff"
APP_BG = "#f4f4f2"
TEXT = "#191919"
TEXT_MUTED = "#666666"
HAIRLINE = "#e7e7e7"
STATUS_COLOR = {"good": "#0aac23", "warning": "#fbb315", "critical": "#dc3c3d",
                "idle": "#8a8a8a"}
SERIES = {"temperature": "#f47230", "relative_humidity": "#257de0"}
CHART_TITLE = {"temperature": "Temperature (°C)",
               "relative_humidity": "Relative humidity (%)"}
MIN_SPAN = {"temperature": 2.0, "relative_humidity": 6.0}


def run_window(config: dict, store: Store, pollers: list[Poller],
               syncer: Optional[Syncer], events: "queue.Queue", demo: bool,
               exit_after: float = 0.0) -> bool:
    import tkinter as tk
    from tkinter import font as tkfont

    import matplotlib
    matplotlib.use("TkAgg")
    import matplotlib.dates as mdates
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    from matplotlib.figure import Figure

    points = config["points"]
    state = {"selected": 0, "hours": int(config.get("default_hours", 24)),
             "dirty": True, "last_draw": 0.0, "hover": None}

    root = tk.Tk()
    root.title(config.get("title", "Lab Environment Monitor"))
    root.configure(bg=APP_BG)
    root.geometry("1180x760")
    root.minsize(900, 600)
    if config.get("fullscreen"):
        root.attributes("-fullscreen", True)
    root.bind("<F11>", lambda _e: root.attributes(
        "-fullscreen", not root.attributes("-fullscreen")))
    root.bind("<Escape>", lambda _e: root.attributes("-fullscreen", False))

    family = tkfont.nametofont("TkDefaultFont").actual("family")

    def font(size: int, bold: bool = False):
        return (family, size, "bold") if bold else (family, size)

    # ---- header ----------------------------------------------------------
    header = tk.Frame(root, bg=APP_BG)
    header.pack(fill="x", padx=20, pady=(14, 6))
    title_text = config.get("title", "Lab Environment Monitor")
    tk.Label(header, text=title_text, bg=APP_BG, fg=TEXT, font=font(18, True)).pack(side="left")
    subtitle = "DEMO: simulated data, nothing is being measured" if demo else f"This PC: {pc_name()}"
    tk.Label(header, text="   " + subtitle, bg=APP_BG,
             fg=STATUS_COLOR["critical"] if demo else TEXT_MUTED,
             font=font(11, demo)).pack(side="left", pady=(6, 0))
    clock = tk.Label(header, text="", bg=APP_BG, fg=TEXT_MUTED, font=font(12))
    clock.pack(side="right")

    # ---- cards -----------------------------------------------------------
    cards_frame = tk.Frame(root, bg=APP_BG)
    cards_frame.pack(fill="x", padx=14)
    cards = []

    def select(index: int) -> None:
        state["selected"] = index
        state["dirty"] = True
        refresh()

    for index, point in enumerate(points):
        card = tk.Frame(cards_frame, bg=SURFACE, highlightthickness=2,
                        highlightbackground=HAIRLINE, cursor="hand2")
        card.grid(row=0, column=index, sticky="nsew", padx=6, pady=6)
        cards_frame.columnconfigure(index, weight=1, uniform="cards")
        name = tk.Label(card, text=point["name"], bg=SURFACE, fg=TEXT, font=font(13, True), anchor="w")
        name.pack(fill="x", padx=14, pady=(10, 0))
        status_row = tk.Frame(card, bg=SURFACE)
        status_row.pack(fill="x", padx=14)
        icon = tk.Canvas(status_row, width=16, height=16, bg=SURFACE, highlightthickness=0)
        icon.pack(side="left")
        status = tk.Label(status_row, text="", bg=SURFACE, fg=TEXT, font=font(11, True), anchor="w")
        status.pack(side="left", padx=(4, 0))
        values = tk.Frame(card, bg=SURFACE)
        values.pack(fill="x", padx=14, pady=(4, 0))
        temp = tk.Label(values, text="--", bg=SURFACE, fg=TEXT, font=font(30, True))
        temp.pack(side="left")
        rh = tk.Label(values, text="", bg=SURFACE, fg=TEXT, font=font(30, True))
        rh.pack(side="left", padx=(22, 0))
        detail = tk.Label(card, text="", bg=SURFACE, fg=TEXT_MUTED, font=font(10), anchor="w")
        detail.pack(fill="x", padx=14, pady=(0, 10))
        for widget in (card, name, status_row, icon, status, values, temp, rh, detail):
            widget.bind("<Button-1>", lambda _e, i=index: select(i))
        cards.append({"frame": card, "icon": icon, "status": status, "temp": temp,
                      "rh": rh, "detail": detail})

    # ---- footer ----------------------------------------------------------
    footer = tk.Frame(root, bg=APP_BG)
    footer.pack(side="bottom", fill="x", padx=20, pady=(0, 12))
    buttons = {}

    def set_hours(hours: int) -> None:
        state["hours"] = hours
        state["dirty"] = True
        refresh()

    for hours in (1, 24, 48):
        # A clickable label rather than a native button, so the selected state
        # looks the same on Windows and macOS.
        button = tk.Label(footer, text=f"Last {hours} h", font=font(11), padx=14, pady=5,
                          cursor="hand2", highlightthickness=1, highlightbackground=HAIRLINE)
        button.bind("<Button-1>", lambda _e, h=hours: set_hours(h))
        button.pack(side="left", padx=(0, 8))
        buttons[hours] = button
    readout = tk.Label(footer, text="Move the pointer over the chart to read a value",
                       bg=APP_BG, fg=TEXT_MUTED, font=font(11))
    readout.pack(side="left", padx=(12, 0))
    sync_label = tk.Label(footer, text="", bg=APP_BG, fg=TEXT_MUTED, font=font(10))
    sync_label.pack(side="right")

    # ---- chart -----------------------------------------------------------
    chart_frame = tk.Frame(root, bg=SURFACE, highlightthickness=1, highlightbackground=HAIRLINE)
    chart_frame.pack(fill="both", expand=True, padx=20, pady=(6, 6))
    figure = Figure(figsize=(10, 5), dpi=100, facecolor=SURFACE)
    axes = {"temperature": figure.add_subplot(2, 1, 1)}
    axes["relative_humidity"] = figure.add_subplot(2, 1, 2, sharex=axes["temperature"])
    figure.subplots_adjust(left=0.065, right=0.955, top=0.87, bottom=0.085, hspace=0.36)
    canvas = FigureCanvasTkAgg(figure, master=chart_frame)
    canvas.get_tk_widget().pack(fill="both", expand=True, padx=4, pady=4)

    # ---- drawing ---------------------------------------------------------
    def with_gaps(times: list[float], values: list[float], interval: float):
        """Break the line where readings are missing, so outages show as gaps."""
        xs, ys = [], []
        limit = max(3 * interval, 90.0)
        previous = None
        for epoch, value in zip(times, values):
            if previous is not None and epoch - previous > limit:
                xs.append(datetime.fromtimestamp(previous + 1))
                ys.append(float("nan"))
            xs.append(datetime.fromtimestamp(epoch))
            ys.append(value)
            previous = epoch
        return xs, ys

    def draw_chart() -> None:
        point = points[state["selected"]]
        now = time.time()
        since = now - state["hours"] * 3600
        interval = float(point.get("interval_s", 30))
        targets = point.get("targets") or {}
        state["hover_lines"] = []
        for quantity, axis in axes.items():
            axis.clear()
            axis.set_facecolor(SURFACE)
            times, values = store.get(point["name"], quantity, since)
            color = SERIES[quantity]
            low_high = []
            spec = targets.get(quantity)
            note = ""
            if spec:
                target, tol = float(spec["target"]), float(spec["tolerance"])
                axis.axhspan(target - tol, target + tol, color=TEXT, alpha=0.06, lw=0)
                axis.axhline(target, color="#9a9a9a", lw=1, ls=(0, (4, 3)))
                low_high += [target - tol, target + tol]
                note = f"   target {target:g} ± {tol:g} (shaded)"
            else:
                sp_times, sp_values = store.get(point["name"], quantity + "_setpoint", since)
                tol = (point.get("tolerances") or {}).get(quantity)
                if sp_times:
                    sp_x, sp_y = with_gaps(sp_times, sp_values, interval)
                    sp_x.append(datetime.fromtimestamp(now))
                    sp_y.append(sp_y[-1])
                    if tol is not None:
                        tol = float(tol)
                        axis.fill_between(sp_x, [v - tol for v in sp_y], [v + tol for v in sp_y],
                                          step="post", color=TEXT, alpha=0.06, lw=0)
                        low_high += [min(sp_values) - tol, max(sp_values) + tol]
                        note = f"   setpoint {sp_values[-1]:g} ± {tol:g} (shaded)"
                    else:
                        low_high += [min(sp_values), max(sp_values)]
                        note = f"   setpoint {sp_values[-1]:g} (dashed)"
                    axis.plot(sp_x, sp_y, color="#9a9a9a", lw=1, ls=(0, (4, 3)), drawstyle="steps-post")
            if times:
                xs, ys = with_gaps(times, values, interval)
                axis.plot(xs, ys, color=color, lw=2, solid_capstyle="round", solid_joinstyle="round")
                axis.plot([xs[-1]], [ys[-1]], marker="o", ms=6, color=color,
                          markeredgecolor=SURFACE, markeredgewidth=1.5)
                axis.annotate(f"{values[-1]:.{point_decimals(point)}f}", (xs[-1], ys[-1]), xytext=(8, 0),
                              textcoords="offset points", va="center", fontsize=10,
                              color=TEXT, annotation_clip=False)
                low_high += [min(values), max(values)]
            else:
                empty = "No readings in this period"
                if quantity == "relative_humidity" and store.latest(point["name"], quantity) is None \
                        and store.latest(point["name"], "temperature") is not None:
                    empty = "This probe measures temperature only"
                axis.text(0.5, 0.5, empty, transform=axis.transAxes,
                          ha="center", va="center", color=TEXT_MUTED, fontsize=11)
            if low_high:
                low, high = min(low_high), max(low_high)
                pad = max((MIN_SPAN[quantity] - (high - low)) / 2.0, (high - low) * 0.15, 0.2)
                axis.set_ylim(low - pad, high + pad)
            axis.set_xlim(datetime.fromtimestamp(since), datetime.fromtimestamp(now))
            title = CHART_TITLE[quantity] + note
            axis.set_title(title, loc="left", fontsize=11, color=TEXT, fontweight="bold", pad=8)
            axis.grid(axis="y", color=HAIRLINE, lw=1)
            axis.set_axisbelow(True)
            for side in ("top", "right", "left"):
                axis.spines[side].set_visible(False)
            axis.spines["bottom"].set_color(HAIRLINE)
            axis.tick_params(colors=TEXT_MUTED, labelsize=9, length=0)
            locator = mdates.AutoDateLocator(minticks=5, maxticks=9)
            axis.xaxis.set_major_locator(locator)
            axis.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, show_offset=False))
            line = axis.axvline(datetime.fromtimestamp(now), color="#9a9a9a", lw=1, visible=False)
            state["hover_lines"].append(line)
        heading = f"{point['name']}: last {state['hours']} hour{'' if state['hours'] == 1 else 's'}"
        if demo:
            heading += "  (simulated data)"
        figure.suptitle(heading, x=0.065, y=0.975, ha="left", fontsize=13, color=TEXT)
        canvas.draw_idle()
        state["dirty"] = False
        state["last_draw"] = now

    def draw_icon(canvas_icon, kind: str) -> None:
        """Status mark as a drawn shape: circle = fine, triangle = out of range,
        crossed square = no data, hollow circle = optional probe not connected. Shape and colour both carry the meaning."""
        canvas_icon.delete("all")
        color = STATUS_COLOR[kind]
        if kind == "good":
            canvas_icon.create_oval(2, 2, 14, 14, fill=color, outline=color)
        elif kind == "warning":
            canvas_icon.create_polygon(8, 1, 15, 14, 1, 14, fill=color, outline=color)
        elif kind == "idle":
            canvas_icon.create_oval(3, 3, 13, 13, outline=color, width=2)
        else:
            canvas_icon.create_rectangle(2, 2, 14, 14, fill=color, outline=color)
            canvas_icon.create_line(5, 5, 11, 11, fill=SURFACE, width=2)
            canvas_icon.create_line(11, 5, 5, 11, fill=SURFACE, width=2)

    def refresh_cards() -> None:
        for index, (point, card) in enumerate(zip(points, cards)):
            kind, icon, label = point_status(point, store, pollers[index].last_error)
            temp = store.latest(point["name"], "temperature")
            rh = store.latest(point["name"], "relative_humidity")
            dew = store.latest(point["name"], "dew_point")
            card["temp"].config(text=f"{temp[1]:.{point_decimals(point)}f} °C" if temp else "--")
            card["rh"].config(text=f"{rh[1]:.1f} %" if rh else "")
            draw_icon(card["icon"], kind)
            card["status"].config(text=label)
            bits = []
            if temp:
                bits.append(f"Updated {datetime.fromtimestamp(temp[0]):%H:%M:%S}")
            if dew:
                bits.append(f"dew point {dew[1]:.1f} °C")
            bits.append(point.get("device", ""))
            card["detail"].config(text="  ·  ".join(b for b in bits if b))
            card["frame"].config(highlightbackground=TEXT if index == state["selected"] else HAIRLINE)

    def refresh() -> None:
        refresh_cards()
        for hours, button in buttons.items():
            active = hours == state["hours"]
            button.config(bg=TEXT if active else SURFACE, fg=SURFACE if active else TEXT)
        if state["dirty"] or time.time() - state["last_draw"] > 60:
            draw_chart()

    def on_move(event) -> None:
        lines = state.get("hover_lines", [])
        if event.inaxes is None or event.xdata is None:
            for line in lines:
                line.set_visible(False)
            readout.config(text="Move the pointer over the chart to read a value")
            canvas.draw_idle()
            return
        point = points[state["selected"]]
        when = mdates.num2date(event.xdata).replace(tzinfo=None)
        epoch = when.timestamp()
        parts = [f"{when:%a %H:%M}"]
        for quantity, unit in (("temperature", "°C"), ("relative_humidity", "%")):
            times, values = store.get(point["name"], quantity, 0)
            if not times:
                continue
            i = min(max(bisect_left(times, epoch), 0), len(times) - 1)
            if i > 0 and abs(times[i - 1] - epoch) < abs(times[i] - epoch):
                i -= 1
            if abs(times[i] - epoch) <= 600:
                parts.append(f"{values[i]:.{point_decimals(point)}f} {unit}")
        for line in lines:
            line.set_xdata([when, when])
            line.set_visible(True)
        readout.config(text="    ".join(parts) if len(parts) > 1 else f"{parts[0]}    no reading")
        canvas.draw_idle()

    canvas.mpl_connect("motion_notify_event", on_move)
    class _Away:
        inaxes = None
        xdata = None

    canvas.mpl_connect("figure_leave_event", lambda _e: on_move(_Away()))

    def tick() -> None:
        try:
            while True:
                _kind, name = events.get_nowait()
                if name == points[state["selected"]]["name"]:
                    state["dirty"] = True
        except queue.Empty:
            pass
        clock.config(text=datetime.now().strftime("%a %d %b %Y   %H:%M:%S"))
        if syncer is not None:
            sync_label.config(text=syncer.status)
        else:
            sync_label.config(text="" if demo else f"Saving to the \"{store.data_dir.name}\" folder")
        refresh()
        root.after(2000, tick)

    failures: list = []
    if exit_after:                    # self-test: close by itself, fail on any error
        def on_error(*exc_info) -> None:
            failures.append(exc_info)
            import traceback
            traceback.print_exception(*exc_info)
            root.destroy()
        root.report_callback_exception = on_error
        root.after(int(exit_after * 1000), root.destroy)
    tick()
    root.mainloop()
    return not failures


# ---------------------------------------------------------------------------
#  Start
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Lab Environment Monitor")
    parser.add_argument("--config", default=None, help="settings file to use")
    parser.add_argument("--demo", action="store_true", help="preview with simulated data")
    parser.add_argument("--headless", action="store_true", help="log without a window")
    parser.add_argument("--exit-after", type=float, default=0.0, metavar="SECONDS",
                        help="close by itself after this long (used by the build's self-test)")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    base = app_dir()
    if sys.stderr is None:            # packaged window program: no console to print to,
        try:                          # so keep error messages in a file beside it
            sys.stderr = open(base / "lab_monitor_errors.log", "a", buffering=1,
                              encoding="utf-8")
        except OSError:
            pass
    if args.demo:
        config = json.loads(json.dumps(DEMO_CONFIG))
        data_dir = Path(tempfile.mkdtemp(prefix="lab_monitor_demo_"))
    else:
        config = load_config(Path(args.config) if args.config else base / CONFIG_NAME)
        data_dir = Path(config.get("data_dir") or "data").expanduser()
        if not data_dir.is_absolute():
            data_dir = base / data_dir

    store = Store(data_dir)
    if args.demo:
        store.preload_demo(config["points"])
    else:
        store.load_history(config["points"])

    stop = threading.Event()
    events: "queue.Queue" = queue.Queue()
    pollers = [Poller(point, store, events, stop) for point in config["points"]]
    for poller in pollers:
        poller.start()

    syncer = None
    if config.get("sync_dir") and not args.demo:
        syncer = Syncer(store, Path(config["sync_dir"]).expanduser(),
                        float(config.get("sync_minutes", 5)), stop)
        syncer.start()

    try:
        if args.headless:
            print(f"Logging {len(pollers)} point(s) into {data_dir}. Press Ctrl+C to stop.")
            deadline = time.monotonic() + args.exit_after if args.exit_after else None
            while deadline is None or time.monotonic() < deadline:
                try:
                    kind, name = events.get(timeout=1.0)
                except queue.Empty:
                    continue
                index = [p["name"] for p in config["points"]].index(name)
                if kind == "reading":
                    latest = store.latest(name, "temperature")
                    print(f"{datetime.now():%H:%M:%S}  {name}: {latest[1]:.1f} degC")
                else:
                    print(f"{datetime.now():%H:%M:%S}  {name}: {pollers[index].last_error}")
        else:
            if not run_window(config, store, pollers, syncer, events, args.demo,
                              args.exit_after):
                return 1
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
